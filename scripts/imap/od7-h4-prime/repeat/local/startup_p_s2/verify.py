"""Recompute the registered startup-only P and S2 observations from sealed archives."""
import argparse
from collections import Counter
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import sys
import tarfile

LOCAL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LOCAL))
from startup import analyze
from control.startup import replay as historical

MAP, PERIOD, TICKS = historical.MAP, historical.PERIOD, historical.TICKS
need = historical.require
at = historical.at


def decode(raw):
    def unique(pairs):
        result = dict(pairs)
        need(len(result) == len(pairs), "duplicate JSON key")
        return result
    return json.loads(raw, object_pairs_hook=unique)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def map_digest(reference, slot, owners):
    roster = reference["roster"]
    fields = dict(ports=roster["ports"], identities=roster["identities"])
    pairs = [dict(primary=x["primary"], backup=x["backup"]) for x in owners]
    return digest(json.dumps(["od7-fixed-owners-v1", fields, slot, pairs],
                             separators=(",", ":"), ensure_ascii=False).encode())


def check_timer(rows, mode, ready, omit_witness):
    origin = at(rows, "timer_origin")
    meta = origin["data"]
    before, after = meta["before_ns"], meta["after_ns"]
    first_poll = at(rows, "timer_first_poll")["ns"]
    first_witness = [r for r in rows if r["event"] == "first_tick"]
    need(len(first_witness) == (0 if omit_witness else 1), "first-tick witness count")
    first = first_witness[0]["ns"] if first_witness else first_poll
    need(meta["period_ns"] == PERIOD and meta["gate_placement"] ==
         ("before_timer" if mode == "s2" else "none")
         and 0 <= before <= after <= origin["ns"] <= first_poll <= first, "timer origin or period")
    if mode == "s2":
        wait = at(rows, "barrier_wait", "tick")["ns"]
        release = at(rows, "barrier_release", "tick")["ns"]
        need(wait <= release <= before and ready <= release, "timer started before S2 release")
    calls = [r for r in rows if r["event"] == "tick_call"]
    returns = [r for r in rows if r["event"] == "tick_return"]
    need(len(calls) == len(returns) == TICKS, "tick call or return count")
    lags, gaps = [], []
    previous = None
    for i, (call, returned) in enumerate(zip(calls, returns, strict=True)):
        offset = i * PERIOD
        need(call["data"] == {"index": i, "due_offset_ns": offset} and
             returned["data"] == {"index": i, "succeeded": True} and
             max(first, before+offset) <= call["ns"] <= returned["ns"], "incorrect tick")
        if previous is not None:
            need(previous <= call["ns"], "overlapping ticks")
            gaps.append(call["ns"] - calls[i-1]["ns"])
        previous = returned["ns"]
        lags.append(max(0, call["ns"]-after-offset))
    closed = at(rows, "closed")["ns"]
    need((previous is None or previous <= closed) and rows[-1]["event"] == "closed",
         "incomplete journal closure")
    return dict(calls=len(calls), returns=len(returns), omitted_witness_control=omit_witness,
                pre_ready_calls=sum(r["ns"] < ready for r in calls),
                pre_ready_returns=sum(r["ns"] < ready for r in returns),
                short_gaps=sum(x < PERIOD//2 for x in gaps), min_gap_ns=min(gaps, default=None),
                max_proved_lag_ns=max(lags, default=None), origin_before_ns=before,
                origin_after_ns=after, first_call_ns=calls[0]["ns"] if calls else None)


def jsonl(blobs, name):
    raw = blobs[name]
    need(raw.endswith(b"\n"), "journal has an incomplete line")
    return [decode(line) for line in raw.splitlines()]


def voting(rows_by_slot, ready, campaign, identities=None, boundaries=None):
    rowset = [r for rows in rows_by_slot.values() for r in rows if r["event"] == "vote_send_submit"]
    wanted = {"MsgRequestPreVote", "MsgRequestVote"}
    ballots = sorted((r for r in rowset if r["data"]["type"] in wanted),
                     key=lambda r: (r["ns"], r["slot"], r["seq"]))
    result = []
    for r in ballots:
        vote = r["data"]
        target = identities.get(vote["to"]) if identities else None
        edge = boundaries[target] if boundaries else None
        result.append(dict(slot=r["slot"], target_slot=target, kind=vote["type"], term=vote["term"],
                           before_all_ready=r["ns"] < ready, before_campaign=r["ns"] < campaign,
                           before_target_bind=(r["ns"] < edge["bind_begin"] if edge else None),
                           before_target_ready=(r["ns"] < edge["serve_polled_pending"] if edge else None),
                           from_ready_ns=r["ns"]-ready, from_campaign_ns=r["ns"]-campaign))
    return result


def check_trace(blobs, spec, plan, member_pids, passed, observations):
    spawn = jsonl(blobs, "startup/spawn.jsonl")
    rows = {i: jsonl(blobs, f"startup/member-{i}.jsonl") for i in range(3)
            if f"startup/member-{i}.jsonl" in blobs}
    expected = set(range(3)) - {spec["omit_member"]}
    need(rows.keys() == expected, "missing or extra participant journal")
    timeline = analyze.audit(plan, spawn, rows)
    if spec["omit_member"] is not None:
        need(not passed and not observations and len(rows) == 2, "omitted member admitted")
        for i, journal in rows.items():
            need(not any(r["event"] in {"barrier_release", "timer_origin", "tick_call",
                                        "campaign_begin", "vote_send_submit"} for r in journal) and
                 any(r["event"] == "barrier_timeout" and
                     r["data"]["point"] in (("tick","campaign") if i == 2 else ("tick",)) for r in journal) and
                 journal[-1]["event"] == "closed" and blobs.get(f"startup/closed-{i}") == b"",
                 f"slot {i} did work without a quorum of listening witnesses")
        proof = decode(blobs["startup/missing-member.json"])
        need(proof["boundary"] == "missing_member" and proof["missing_slot"] == spec["omit_member"] and
             proof["closed"] == [i in rows for i in range(3)] and proof["placement_admitted"] is False
             and all(proof[k] == 0 for k in ("preload_operations","warmup_gets","planned_gets")),
             "missing-member outcome differs")
        return dict(control="omitted_member", observed_slots=sorted(rows), no_calls=True)

    pids = [r["pid"] for r in timeline["members"]]
    need(member_pids is None or member_pids == pids, "recorded processes differ from owner witness")
    ready = max(at(journal, "serve_polled_pending")["ns"] for journal in rows.values())
    campaign = at(rows[2], "campaign_begin")["ns"]
    returned = at(rows[2], "campaign_return")
    need(campaign <= returned["ns"], "campaign return precedes its call")
    if spec["position"] == "s2":
        need(at(rows[2], "barrier_release", "campaign")["ns"] <= campaign and ready <= campaign,
             "S2 campaign before all listeners")
    timers = [check_timer(journal, spec["position"], ready, i == spec["omit_tick"])
              for i,journal in rows.items()]
    for i in rows:
        need(blobs.get(f"startup/closed-{i}") == b"", "missing close marker")
    need(blobs.get("startup/stop") == b"", "missing stop marker")
    if passed:
        need(not timeline["missing_evidence"], "successful startup has missing timeline evidence")
    if spec["omit_tick"] is not None:
        need(not passed, "omitted tick witness admitted")
    if not passed and "startup/refused-tick-drain.json" in blobs:
        proof = decode(blobs["startup/refused-tick-drain.json"])
        need(proof["target_tick_returns"] == TICKS and proof["closed"] == [True]*3 and
             proof["observed_before_stop"] == proof["observed_after_close"] == [TICKS]*3 and
             proof["stop_created"] is True and proof["placement_admitted"] is False,
             "refusal drain differs")
    ids = {r["data"]["local_id"]:i for i,journal in rows.items() for r in journal if r["event"] == "state"}
    boundaries = {r["slot"]:r["bounds"] for r in timeline["members"]}
    ballots = voting(rows,ready,campaign,ids,boundaries)
    if spec["position"] == "s2":
        need(not any(r["before_all_ready"] for r in ballots) and not timeline["early_attempts"] and
             not any(t["pre_ready_calls"] for t in timers), "S2 early tick or vote")
    states = []
    grants = []
    for i,journal in rows.items():
        for r in journal:
            data = r["data"]
            if (r["event"] == "vote_step_return" and data["type"] in
                    {"MsgRequestPreVoteResponse","MsgRequestVoteResponse"} and not data["reject"]):
                grants.append(dict(candidate=i, voter=ids[data["from"]], term=data["term"],
                                   kind=data["type"], from_ready_ns=r["ns"]-ready,
                                   from_campaign_ns=r["ns"]-campaign))
            if r["event"] != "state":
                continue
            states.append(dict(slot=i, from_ready_ns=r["ns"]-ready,
                               from_campaign_ns=r["ns"]-campaign, term=data["term"],
                               leader_slot=ids.get(data["leader"]), role=data["role"], point=data["point"]))
    states.sort(key=lambda r:r["from_ready_ns"])
    grants.sort(key=lambda r:r["from_ready_ns"])
    return dict(ready_ns=ready, campaign_ns=campaign, campaign_before_ready=campaign < ready,
                campaign_return_ns=returned["ns"], campaign_succeeded=returned["data"]["succeeded"],
                timers=timers, ballots=ballots, early_connect_failures=timeline["early_attempts"],
                ambiguous_early_attempts=timeline["ambiguous"],
                timeline_issues=timeline["missing_evidence"], vote_counts=timeline["vote_counts"],
                terms_by_slot={m["slot"]:m["terms"] for m in timeline["members"]}, state_transitions=states,
                observed_grants=grants,
                listeners=[dict(slot=m["slot"], bind_ns=m["bounds"]["bind_begin"],
                                serving_ns=m["bounds"]["serve_polled_pending"]) for m in timeline["members"]])


def audit_attempt(blobs, side, spec):
    def doc(name):
        return decode(blobs[name])

    receipt, config, plan = (doc(n) for n in ("receipt.json", "config.json", "startup/plan.json"))
    mode, record = spec["position"], spec["record"]
    barrier = mode == "s2"
    need(receipt == side["receipt"] and receipt["tag"] == spec["tag"] and
         receipt["build"] == spec["build"] and receipt["record"] is record and
         receipt["barrier"] is barrier and receipt["scope"] == "local_loopback" and
         receipt["qualification"] is False and receipt["shape"] == receipt["family"] == "startup" and
         receipt["registration_exit"] == 0 and
         receipt["mask"] == "off" and not receipt["reverse"] and receipt["mode"] == "legacy" and
         config["network"] == {"kind": "local_loopback"} and config["quickack_variant"] == "E" and
         all(receipt[p] == spec[p] for p in ("harness_sha256", "server_sha256")),
         "attempt scope, mode, or binary differs")
    if "overlay_sha256" in spec:
        need(receipt["overlay_sha256"] == spec["overlay_sha256"], "overlay mismatch")
    launch = doc("launch.json")
    startup_env = {k.removeprefix("HC_OD7_LOCAL_STARTUP_"): v for k,v in launch["env"].items()
                   if k.startswith("HC_OD7_LOCAL_STARTUP_")}
    gates = {k: v for k,v in startup_env.items() if k != "DIR"}
    expected_env = dict(DELAYS_MS=receipt["delays"], RECORD=str(int(record)), ONLY="1")
    if barrier:
        expected_env["BARRIER"] = "1"
    if spec["omit_member"] is not None:
        expected_env["OMIT_MEMBER"] = str(spec["omit_member"])
    if spec["omit_tick"] is not None:
        expected_env["OMIT_TICK"] = str(spec["omit_tick"])
    need(gates == expected_env and launch["argv"][-1] == "od7_local_162" and
         Path(startup_env["DIR"]).name == "startup" and
         launch["env"]["HC_OD7_REPEAT_OBSERVATION"] == "off", "runtime startup inputs differ")
    started, finished = (datetime.fromisoformat(receipt[key]) for key in ("started", "finished"))
    need(started.tzinfo and finished.tzinfo and started < finished, "invalid attempt chronology")
    need(plan == dict(order=[2, 0, 1], delays_ms=spec["delays_ms"], barrier=barrier, only=True,
                      record=record, omit_tick=spec["omit_tick"], omit_member=spec["omit_member"]) and
         [int(p) for p in receipt["delays"].split(",")] == spec["delays_ms"], "startup input differs")
    ref = doc("reference.json")
    owner_pairs = ref["owners"]
    ref_sha = digest(blobs["reference.json"])
    need(ref["build"] == {"harness_sha256": receipt["harness_sha256"],
                          "daemon_sha256": receipt["server_sha256"]} and
         ref["leader_slot"] == 2 and len(owner_pairs) == 271 and
         map_digest(ref, 2, owner_pairs) == ref["map_sha256"] == MAP, "frozen owner map or build differs")
    native_entries = {p.removeprefix("evidence/"): digest(b) for p,b in blobs.items()
                      if p.startswith("evidence/") and p != "evidence/manifest.json"}
    if "evidence/verdict.json" not in blobs:
        need(spec["omit_member"] is not None and not native_entries and
             receipt["native_exit"] != 0 and receipt["exit_code"] != 0,
             "native verdict absent")
        seal = {}
        verdict = dict(passed=False, attempted_blocks=0, error="registered omitted member")
    else:
        seal = doc("evidence/manifest.json")["files"]
        need(seal == native_entries, "native manifest differs")
        verdict = doc("evidence/verdict.json")
    passed = verdict["passed"]
    need(type(passed) is bool and passed == (receipt["exit_code"] == receipt["native_exit"] == 0) and
         (passed or (receipt["exit_code"],receipt["native_exit"]) == (1,101)) and
         verdict["attempted_blocks"] == 0 and not any("preload" in n or n.startswith("evidence/block-")
                                                     or n == "evidence/run.json" for n in blobs),
         "unexpected workload or exit code")
    observations = {}
    member_pids = None
    for boundary in ("initial", "stable", "stable-after-initial-refusal", "startup-final"):
        name = f"owners-{boundary}.json"
        if name not in seal:
            continue
        proof = doc("evidence/"+name)
        pids = proof["member_pids"]
        need(proof["boundary"] == boundary and proof["reference_sha256"] == ref_sha and
             len(pids) == len(set(pids)) == 3 and all(type(pid) is int and pid > 0 for pid in pids),
             "owner boundary, PID or reference differs")
        need(member_pids is None or member_pids == pids, "process changed across boundaries")
        member_pids = pids
        observed = proof["observation"].get("Ok")
        if observed is None:
            need(not proof["passed"], "missing admitted owner observation")
            observations[boundary] = dict(passed=False, leader=None, term=None, matching_pairs=None)
            continue
        slot = observed["leader_slot"]
        leader = observed["placement"]["leader"]
        raw_pairs = observed["owners"]
        need(slot in (0, 1, 2) and type(leader["term"]) is int and leader["term"] >= 1 and
             len(raw_pairs) == 271 and proof["map_sha256"] == map_digest(ref, slot, raw_pairs),
             "owner coordinates or digest differs")
        match = sum(a == b for a,b in zip(raw_pairs, owner_pairs, strict=True))
        need(not proof["passed"] or slot == 2 and match == 271, "incorrect owner placement admitted")
        observations[boundary] = dict(passed=proof["passed"], leader=slot, term=leader["term"],
                                      matching_pairs=match)
    if passed:
        need(all(observations[b] == dict(passed=True, leader=2, term=1, matching_pairs=271)
                 for b in ("initial", "stable", "startup-final")), "missing or changed placement")
        proof = doc("evidence/startup-only.json")
        need(proof == dict(admitted=True, election_term=1, planned_gets=0, warmup_gets=0,
                           preload_operations=0, record=record, barrier=barrier), "missing startup-only receipt")
        control = doc("evidence/owner-controls-162.json")
        need(control["control"] == "cloned_stable_observation" and
             control["role_swaps_rejected"] == list(range(271)) and
             control["alternate_leaders_rejected"] == [0, 1] and
             control["changed_term_rejected"] is control["restored_accepted"] is True,
             "owner mutations escaped comparator")
    else:
        need("startup-only.json" not in seal, "refusal contains admission")
    if spec["omit_tick"] is not None:
        need(verdict.get("error") ==
             f"missing or duplicated startup first_tick at slot {spec['omit_tick']}",
             "omitted-tick refusal did not reach the witness comparator")
    trace = None
    names = [name for name in blobs if name.startswith("startup/") and name.endswith(".jsonl")]
    if record:
        trace = check_trace(blobs, spec, plan, member_pids, passed, observations)
    else:
        need(not names, "disabled recorder produced a journal")
    markers = {int(name[-1]):int(blobs[name]) for name in blobs if re.fullmatch(r"startup/listening-[0-2]",name)}
    if not barrier:
        need(not markers, "P produced S2 listener barriers")
    elif member_pids is not None:
        need(markers == dict(enumerate(member_pids)), "listener markers do not identify owner processes")
    elif spec["omit_member"] is not None:
        need(set(markers) == {0,1,2}-{spec["omit_member"]}, "missing-member marker set differs")
    refusal = None
    if not passed:
        initial = observations.get("initial", {})
        stable = observations.get("stable", {})
        late = observations.get("startup-final", {})
        if spec["omit_member"] is not None:
            refusal = "missing_member"
        elif spec["omit_tick"] is not None:
            refusal = "missing_tick_witness"
        elif initial.get("passed") is False:
            refusal = "initial_placement"
        elif stable.get("passed") is False:
            refusal = "stable_placement"
        elif any(c.get("term", 1) not in (1, None) for c in (initial,stable)):
            need(verdict.get("error") == historical.TERM_ERROR, "wrong term diagnostic")
            refusal = "higher_term"
        elif late.get("passed") is False:
            refusal = "final_placement"
        else:
            refusal = "unclassified_startup_refusal"
        failed_boundaries = {"initial_placement":"initial","stable_placement":"stable",
                             "final_placement":"startup-final"}
        if refusal in failed_boundaries:
            need(doc(f"evidence/owners-{failed_boundaries[refusal]}.json")["error"] == verdict["error"],
                 "owner refusal differs from verdict")
    return dict(tag=spec["tag"], pair=spec["pair"], mode=mode, record=record, passed=passed,
                delays_ms=spec["delays_ms"],
                archive_sha256=side["sha256"], observations=observations, trace=trace,
                native_exit=receipt["native_exit"], zero_get_blocks=True,
                refusal=refusal), started, finished


def check_roster(cases):
    tags = [r["tag"] for r in cases]
    need(len(tags) == len(set(tags)) == 22, "invalid registered population")
    for i,spec in enumerate(cases,1):
        need(spec["position"] in ("p", "s2") and type(spec["record"]) is bool and
             spec["tag"] == f"u{i:02}-{spec['position']}" and spec["term_control"] is False and
             spec["delays_ms"] in ([0,0,0], [400,0,0], [0,400,0], [0,0,400]) and
             spec["omit_tick"] in (None,1) and spec["omit_member"] in (None,0),
             "invalid registration")
        if not spec["record"]:
            need(spec["delays_ms"] == [0,0,0] and spec["omit_tick"] is None and spec["omit_member"] is None,
                 "recording disabled in an instrumented control")
    for pair, slot in enumerate((None,0,1,2,2,1,0,None,None,None),1):
        subset = cases[2*(pair-1):2*pair]
        delays = [400 if i == slot else 0 for i in range(3)]
        need(all(c["pair"] == pair and c["delays_ms"] == delays and c["record"] == (pair <= 8)
                 and c["omit_member"] is None and c["omit_tick"] is None for c in subset)
             and [c["position"] for c in subset] == (["p","s2"] if pair%2 else ["s2","p"]),
             "paired roster or order differs")
    for case, (member,tick) in zip(cases[-2:],((0,None),(None,1)),strict=True):
        need(case["pair"] is None and case["position"] == "s2" and case["record"] and
             case["delays_ms"] == [0,0,0] and (case["omit_member"],case["omit_tick"]) == (member,tick),
             "negative roster differs")
    need(len({tuple(c[k] for k in ("build","harness_sha256","server_sha256","overlay_sha256"))
              for c in cases}) == 1, "policies ran on different diagnostic binaries")
    return tags


def verify(work):
    registration = (work/"registration.json").read_bytes()
    registered = decode(registration)
    cases = registered["startup_cases"]
    need(decode((work/"seal.json").read_bytes()) == {"registration_sha256":digest(registration)}
         and registered["qualification"] is False, "registration seal differs")
    tags = check_roster(cases)
    actual = {f.name.removesuffix(".tar.gz") for f in (work/"runs").glob("*.tar.gz")}
    need(actual == set(tags[:len(actual)]), "archives do not form the registered prefix")
    rows, timings, archives, dispatch = [], [], set(), []
    for spec in cases:
        tag = spec["tag"]
        path = work/"runs"/(tag+".tar.gz")
        if not path.is_file():
            rows.append(dict(tag=tag, outcome="unissued"))
            continue
        try:
            side = decode(path.with_name(tag+".json").read_bytes())
            need(side["sha256"] not in archives, "reused archive")
            blobs = historical.load_archive(path, side)
            if "runner_sha256" in registered:
                need(registered["runner_sha256"] == digest(blobs["runner.py.txt"])
                     == side["receipt"]["runner_sha256"], "runner differs from registration")
            receipt = side["receipt"]
            stamp = dict(tag=tag,sha256=side["sha256"],files=side["files"],
                         **{key:receipt[key] for key in ("started","finished","exit_code","native_exit")})
            saved_dispatch = work/"dispatch"/(tag+".json")
            if saved_dispatch.exists() or (work/"complete.json").exists():
                need(decode(saved_dispatch.read_bytes()) == stamp, "dispatch receipt differs")
            need(receipt["min_space"] >= registered["floor"], "recorded reserve was exceeded")
            result, began, ended = audit_attempt(blobs, side, spec)
            need(not timings or timings[-1] <= began, "attempts overlap or are out of sequence")
            archives.add(side["sha256"])
            timings.append(ended)
            dispatch.append(stamp)
            if result["passed"]:
                result["outcome"] = "passed"
            elif result["refusal"] != "unclassified_startup_refusal":
                result["outcome"] = "native_refused"
            else:
                result["outcome"] = "unclassified_refusal"
            rows.append(result)
        except (ValueError, KeyError, TypeError, OSError, tarfile.TarError) as exc:
            reason = re.sub(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])", "<address>", str(exc))
            if isinstance(exc, OSError):
                reason = "unreadable evidence file"
            rows.append(dict(tag=tag, outcome="evidence_incomplete", reason=f"{type(exc).__name__} {reason}"))
    complete = work/"complete.json"
    if complete.exists() and len(dispatch) == len(cases):
        need(decode(complete.read_bytes()) == dict(registration_sha256=digest(registration),
                                                  starts=dispatch,qualification=False),
             "completion stamp differs")
    rosters = Counter((r.get("mode"), r.get("record"), r["outcome"]) for r in rows)
    pairs = []
    for pair in range(1,11):
        complete = {r["mode"]:r for r in rows if r.get("pair") == pair}
        if complete.keys() == {"p","s2"}:
            p,s2 = complete["p"],complete["s2"]
            pairs.append(dict(pair=pair, record=p["record"], delays_ms=p["delays_ms"],
                              p=p["outcome"], s2=s2["outcome"], p_refusal=p["refusal"],
                              s2_refusal=s2["refusal"]))
    return dict(qualification=False, registration_sha256=digest(registration), rows=rows,pairs=pairs,
                counts=[dict(mode=m,record=r,outcome=o,n=n) for (m,r,o),n in rosters.items()])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("outdir", type=Path)
    args = parser.parse_args()
    result = verify(args.work)
    args.outdir.mkdir(parents=True, exist_ok=True)
    with (args.outdir/"replay.json").open("x", encoding="utf-8", newline="\n") as out:
        json.dump(result, out, sort_keys=True, indent=2)
        out.write("\n")
    for row in result["rows"]:
        print(row["tag"], row["outcome"], row.get("reason", ""))
    sys.exit(0 if all(r["outcome"] in {"passed", "native_refused"} for r in result["rows"]) else 2)
