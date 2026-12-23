"""Preregistered, synthetic read campaigns. No network, runner or release writes."""
from copy import deepcopy
from hashlib import sha256
import json

from d1_208 import make_d1, verify_d1
from historical208 import BUDGET, FAMILIES, need
from r9_208 import make_group, verify_group

SCHEMA = "od7-group-model-v2"
KEYS = tuple(f"{size}-{point}" for size in (128, 4096)
             for point in ("inflight_1", "util_50", "util_80"))
PLAN = {"pilot": [(200, "owner")],
        "reads": [(rtt, route) for rtt in (200, 500, 1000) for route in ("owner", "non_owner")]}
BUILD = "candidate-model-R9-default-off"
LAYOUT = {"primary": [i % 3 for i in range(271)], "backup": [(i+1) % 3 for i in range(271)],
          "ports": list(range(18000, 18012)), "leader": 0}
RESERVE = 64 * 1024**2


def raw(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return sha256(raw(value).encode()).hexdigest()


def strict_loads(text):
    def unique(items):
        result = {}
        for k, v in items:
            need(k not in result, "duplicate JSON field")
            result[k] = v
        return result

    def reject(s):
        raise ValueError(f"invalid number {s}")

    return json.loads(text, object_pairs_hook=unique, parse_constant=reject)


def plan(scope, attempt=1):
    """External expectation. A fresh attempt gets a separate complete model passport."""
    need(scope in PLAN and type(attempt) is int and 1 <= attempt <= 99, "planning input")
    spec = dict(scope=scope, attempt=attempt, build=digest(BUILD), budget=digest(BUDGET),
                host=digest(["synthetic-linux", "boot-1"]), seed=75007, candidate="E", timer="R8",
                r11=digest(LAYOUT), keys=list(KEYS), max_read_wait_ms=500, adr_0024=True,
                layout="single_host", required=PLAN[scope], reserved_per_direction=24,
                observer_cost="separate_endpoints", release_eligible=False)
    cid = digest(spec)
    groups = []
    for i, (rtt, route) in enumerate(PLAN[scope]):
        group = digest([cid, rtt, route])
        generation = 10000 * attempt + (1000 if scope == "reads" else 0) + i + 1
        roster = digest([LAYOUT, [[slot, generation] for slot in range(3)]])
        groups.append(dict(campaign=cid, group=group, registration=digest([group, roster]),
                           generation=generation, host=spec["host"], build=spec["build"],
                           attempt=attempt, roster=roster, rtt_us=rtt, route=route))
    # No tuples remain in the persisted passport.
    return strict_loads(raw(dict(**spec, campaign=cid, groups=groups)))


def journal(binding):
    return dict(binding=binding.copy(), persistent=True, tmpfs=False, flush="per_certified_mutation",
                journal_dir_id=digest([binding, "journal"]), probe_dir_id=digest([binding, "journal"]),
                same_device=True, min_free_bytes=RESERVE, samples=10000, payload_bytes=4096,
                method="sequential_write_then_File::sync_data", p99_ns=290000, complete=True)


def cell_receipt(binding, key, disk, d1, r9, measured):
    return dict(binding=binding.copy(), key=key, journal_sha256=digest(disk),
                r9_sha256=digest(r9), d1_sha256=digest(d1),
                samples=10000, successful=10000, drained=True, state_ok=True, get_ns=measured)


def group_fixture(binding):
    r9 = make_group(binding.copy())
    idle = verify_group(r9, binding)["idle_ns"]
    disk = journal(binding)
    cells = []
    for i, key in enumerate(KEYS):
        d1 = make_d1(binding.copy(), key)
        local = verify_d1(d1, binding, key)
        target = local + (2 if binding["route"] == "owner" else 3) * idle + 300000
        # Alternate exact equality and one ns of headroom. There is no real GET.
        get_ns = target - i % 2
        proof = cell_receipt(binding, key, disk, d1, r9, get_ns)
        cells.append(dict(key=key, d1=d1, receipt=proof, get_ns=get_ns))
    return dict(binding=binding.copy(), journal=disk, r9=r9, cells=cells)


def fixture(scope, attempt=1):
    passport = plan(scope, attempt)
    scenarios = []
    for b in passport["groups"]:
        if not scenarios or scenarios[-1]["rtt_us"] != b["rtt_us"]:
            scenarios.append(dict(rtt_us=b["rtt_us"], groups=[]))
        scenarios[-1]["groups"].append(group_fixture(b.copy()))
    return dict(schema=SCHEMA, passport=passport, scenarios=scenarios, publishable=False)


def seal(bundle):
    """Synthetic custody record passed separately, never read from a submitted payload."""
    return dict(passport=digest(bundle["passport"]), scenarios=digest(bundle["scenarios"]))


def evaluate_group(row, expected, sources):
    need(set(row) == {"binding", "journal", "r9", "cells"}, "group shape")
    need(raw(expected) == raw(row["binding"]), "attempt, group or registration")
    disk = row["journal"]
    need(raw(disk) == raw(journal(expected)), "journal or fsync model")
    checked = verify_group(row["r9"], expected)
    need(checked["slots"] == 24 and set(checked["loaded_ns"]) == set(KEYS),
         "unregistered extra probes or missing profile")
    need([c["key"] for c in row["cells"]] == list(KEYS), "incomplete, duplicate or reordered cells")
    f = FAMILIES["read"]
    need((f["k"], f["n_owner"], f["n_non_owner"], f["f"], f["c_us"]) ==
         (1, 2, 3, 0, 300), "contract changed")
    result = []
    calibrations = {}
    for cell in row["cells"]:
        need(set(cell) == {"key", "receipt", "d1", "get_ns"}, "cell shape")
        key, d1, measured = cell["key"], cell["d1"], cell["get_ns"]
        need(type(measured) is int and measured > 0, "GET p99")
        local = verify_d1(d1, expected, key)
        need(type(local) is int and local > 0 and d1["source_id"] not in sources, "reused D1")
        sources.add(d1["source_id"])
        cal = d1["calibration"]
        shared = raw([cal["rates"], cal["saturation_ops_s"]])
        size = d1["payload_bytes"]
        need(calibrations.setdefault(size, shared) == shared, "D1 split size calibration")
        need(raw(cell["receipt"]) == raw(cell_receipt(expected, key, disk, d1, row["r9"], measured)),
             "receipt join")
        r = checked["idle_ns"]
        hops = f["n_" + expected["route"]]
        limit = local + hops * r + f["c_us"] * 1000
        result.append(dict(rtt_us=expected["rtt_us"], route=expected["route"], key=key,
                           local_ns=local, idle_ns=r, loaded_ns=checked["loaded_ns"][key],
                           get_ns=measured, budget_ns=limit, margin_ns=limit-measured,
                           verdict="pass" if measured <= limit else "miss",
                           claim_withheld=measured > 1000 * f["reference_ceiling_us"]))
    return result


def assess(bundle, expected, custody):
    """Caller supplies an independently selected passport and evidence seal."""
    out = dict(status="incomplete", verdict=None, publishable=False, release_eligible=False,
               source="synthetic", cells=[], error=None)
    try:
        need(set(bundle) == {"schema", "passport", "scenarios", "publishable"}
             and bundle["schema"] == SCHEMA and bundle["publishable"] is False, "model envelope")
        need(raw(expected) == raw(plan(expected["scope"], expected["attempt"])) and
             raw(bundle["passport"]) == raw(expected), "passport")
        expected_rtt = sorted({item[0] for item in expected["required"]})
        runs = bundle["scenarios"]
        need(raw([s["rtt_us"] for s in runs]) == raw(expected_rtt), "one scenario per RTT")
        cells, sources = [], set()
        for scenario in runs:
            need(set(scenario) == {"rtt_us", "groups"}, "scenario shape")
            wanted = [b for b in expected["groups"] if b["rtt_us"] == scenario["rtt_us"]]
            need(len(scenario["groups"]) == len(wanted), "group coverage")
            for row, b in zip(scenario["groups"], wanted, strict=True):
                cells.extend(evaluate_group(row, b, sources))
        need(seal(bundle) == custody, "changed evidence bytes")
        need(len(cells) == len(expected["groups"]) * 6, "read matrix")
        out.update(status="complete", cells=cells,
                   verdict="miss" if any(c["margin_ns"] < 0 for c in cells) else "pass")
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError) as exc:
        out["error"] = str(exc)
    return out


def checks(bundle, expected, custody):
    """Re-sign mutations except the deliberately corrupt seal. Test semantic gates too."""
    old = fixture("pilot")["scenarios"][0]["groups"][0]
    retry = group_fixture(plan("reads", 2)["groups"][0])
    cases = {}

    def record(label, mutate, reason=None, preserve=False):
        trial = deepcopy(bundle)
        runs = trial["scenarios"]
        left, right = runs[0]["groups"]
        mutate(trial, runs, left, right)
        result = assess(trial, expected, custody if preserve else seal(trial))
        need(result["status"] == "incomplete" and result["error"] and
             result["verdict"] is None and not result["cells"] and not result["publishable"], label)
        if reason:
            need(reason in result["error"], f"{label} failed for {result['error']}")
        cases[label] = result["error"]

    def replace_d1(g, other):
        cell = g["cells"][0]
        cell["d1"] = deepcopy(other["cells"][0]["d1"])
        cell["receipt"]["d1_sha256"] = digest(cell["d1"])

    def altered_value(g):
        c = g["cells"][0]
        c["get_ns"] += 1
        c["receipt"]["get_ns"] = c["get_ns"]

    record("pilot_into_reads", lambda b, r, g, h: r[0]["groups"].__setitem__(0, old))
    record("retry_one_cell", lambda b, r, g, h: g["cells"].__setitem__(0, retry["cells"][0]))
    record("retry_one_group", lambda b, r, g, h: r[0]["groups"].__setitem__(0, retry))
    record("missing_last_group", lambda b, r, g, h: r[2]["groups"].pop())
    record("other_D1_same_L", lambda b, r, g, h: replace_d1(g, h))
    record("other_RTT_D1", lambda b, r, g, h: replace_d1(g, r[2]["groups"][0]))
    record("other_idle", lambda b, r, g, h: g["r9"]["windows"].__setitem__(0, h["r9"]["windows"][0]))
    record("other_journal", lambda b, r, g, h: g.update(journal=h["journal"]))
    record("below_reserve", lambda b, r, g, h: g["journal"].update(min_free_bytes=RESERVE-1))
    record("lost_drain", lambda b, r, g, h: g["cells"][-1]["receipt"].update(drained=False))
    record("lost_receipt", lambda b, r, g, h: g["cells"][-1].pop("receipt"))
    record("duplicate_ID", lambda b, r, g, h: g["cells"].__setitem__(1, g["cells"][0]))
    record("shared_L", lambda b, r, g, h: r[0].update(local_p99_us=100))
    record("unknown_v1", lambda b, r, g, h: b.update(report_version=1))
    record("forged_passport", lambda b, r, g, h: b["passport"].update(build="b"*64))
    record("other_host", lambda b, r, g, h: g["binding"].update(host="a"*64))
    record("same_endpoint", lambda b, r, g, h: h.update(binding=g["binding"]))
    record("duplicate_scenario", lambda b, r, g, h: r.append(r[1]), "one scenario")
    record("missing_scenario", lambda b, r, g, h: r.pop(), "one scenario")
    record("forged_publication", lambda b, r, g, h: b.update(publishable=True))
    record("bool_for_ns", lambda b, r, g, h: g["cells"][0].update(get_ns=True))
    record("custody", lambda b, r, g, h: altered_value(g), "changed evidence", True)
    trial = deepcopy(bundle)
    altered_value(trial["scenarios"][0]["groups"][0])
    miss = assess(trial, expected, seal(trial))
    need(miss["verdict"] == "miss" and miss["cells"][0]["margin_ns"] == -1, "one ns over")
    return dict(rejected=cases, miss=miss["cells"][0], publishable=False)
