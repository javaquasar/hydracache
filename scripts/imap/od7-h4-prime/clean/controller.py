"""Plan and replay the §174 clean B→E protocol without controlling a stand."""

import argparse
from copy import deepcopy
import hashlib
import json
from pathlib import Path, PurePosixPath
import re


HERE = Path(__file__).resolve()
ROOT = HERE.parents[4]
PROTOCOL = "docs/testing/imap/0.75/od7-local-174/PROTOCOL.md"
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
MODES = ("linux", "c1")
CELLS = (("B", "linux"), ("E", "linux"), ("B", "c1"), ("E", "c1"))
POLICIES = ("B", "E")
ORDERS = ("ABBABAAB", "BAABABBA", "BAABABBA", "ABBABAAB")
POPS = ("all", "follower_slot_0", "follower_slot_1")
CLOCKS = ("reply_from_schedule", "reply_from_sdk")
ARMS = ("A", "B")
RARE = ("sdk_n", "sdk_ge_25_ms", "sdk_ge_40_ms", "sdk_p9999_ns")


def need(condition, message):
    if not condition:
        raise ValueError(message)


def digest(value):
    canonical = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                           separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def file_sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def is_sha(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def fields(value, expected, message):
    need(type(value) is dict and value.keys() == set(expected), message)


def _roster():
    rows = []

    def add(phase, mode, policy, order, replicate, suffix):
        rows.append(dict(slot=len(rows), attempt_id=f"{phase}-{policy.lower()}-{mode}-{suffix}",
                         phase=phase, mode=mode, policy=policy, order=order, replicate=replicate,
                         ops=16384 if mode == "c1" else 12288, warmup=1024, profile="plain",
                         sensors="off", arm_a={"generator": mode, "marked": False},
                         arm_b={"generator": mode, "marked": False}))

    for replicate, order in enumerate(ORDERS, start=1):
        for policy, mode in CELLS if replicate in (1, 4) else reversed(CELLS):
            add("aa", mode, policy, order, replicate, str(replicate))
    for mode in MODES:
        for index, pair in enumerate((POLICIES, POLICIES[::-1]), start=1):
            for policy in pair:
                add("comparison", mode, policy, ORDERS[index - 1], index, str(index))
    return rows


def make_plan(scope, protocol_sha256, build_sha256, sources, calibration_sha256=None):
    """Describe local reproduction and future measurement identities in an offline plan."""
    need(isinstance(scope, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", scope), "invalid scope")
    need(is_sha(protocol_sha256) and is_sha(build_sha256), "invalid protocol or build hash")
    need(calibration_sha256 is None or is_sha(calibration_sha256), "invalid calibration hash")
    need(type(sources) is dict and bool(sources), "source pins required")
    for name, pin in sources.items():
        need(isinstance(name, str) and is_sha(pin), "invalid source pin")
        path = PurePosixPath(name)
        need(name == path.as_posix() and path.parts and not path.is_absolute()
             and "\\" not in name and ":" not in name
             and not any(part in (".", "..") for part in path.parts), "invalid source path")
    plan = dict(schema_version=1, scope=scope, protocol_sha256=protocol_sha256,
                build_sha256=build_sha256, sources=deepcopy(sources),
                calibration_sha256=calibration_sha256, slots=_roster(),
                workload=dict(family="read", route="owner", payload_bytes=128, seed=75007,
                              leader_slot=2, map_sha256=MAP, nominal_rtt_us=200,
                              linux_rate_hz=1745.185762579507, pacer_cpu=4),
                qualification=False, execution_authorized=False)
    return dict(plan, plan_sha256=digest(plan))


def validate_plan(plan):
    need(type(plan) is dict, "plan must be an object")
    required = ("scope", "protocol_sha256", "build_sha256", "sources", "calibration_sha256")
    need(all(name in plan for name in required), "incomplete plan")
    expected = make_plan(*(plan[name] for name in required))
    need(digest(plan) == digest(expected), "plan differs from the deterministic roster or its seal")


def _validate_measurements(slot, ranks, rare):
    fields(ranks, ARMS, "both inner arm ranks required")
    for ar in ARMS:
        fields(ranks[ar], POPS, "all and both followers required")
        for pop in POPS:
            clocks = ranks[ar][pop]
            fields(clocks, CLOCKS, "both measurement clocks required")
            need(all(type(v) is int and v > 0 for v in clocks.values()), "invalid p99")
            need(clocks["reply_from_schedule"] >= clocks["reply_from_sdk"], "p99 clocks out of order")
    if slot["mode"] == "linux":
        need(rare is None, "C1 pause metrics cannot appear in a paced row")
        return
    fields(rare, ARMS, "both C1 pause summaries required")
    for ar in ARMS:
        values = rare[ar]
        fields(values, RARE, "incomplete C1 pause summary")
        need(all(type(v) is int for v in values.values()), "invalid C1 pause type")
        n = slot["ops"] * 4
        p9999, over25, over40 = (values[k] for k in ("sdk_p9999_ns", "sdk_ge_25_ms", "sdk_ge_40_ms"))
        need(values["sdk_n"] == n and 0 <= over40 <= over25 <= n, "invalid C1 denominator or pause counts")
        p99 = ranks[ar]["all"]["reply_from_sdk"]
        need(p9999 >= p99, "C1 p99.99 below p99")
        rank99 = (n * 99 + 99) // 100
        rank9999 = (n * 9999 + 9999) // 10000
        for threshold, count in ((25_000_000, over25), (40_000_000, over40)):
            need((p99 >= threshold) == (count > n - rank99), "C1 p99 and counts disagree")
            need((p9999 >= threshold) == (count > n - rank9999), "C1 p99.99 and counts disagree")


def record(plan, slot, archive_sha256, ranks=None, technical_failure=None, *,
           rare=None, origin="simulated"):
    """Build an offline envelope after the evidence reader verifies an attempt."""
    validate_plan(plan)
    need(type(slot) is int and 0 <= slot < len(plan["slots"]), "invalid record slot")
    row = plan["slots"][slot]
    need(origin in ("simulated", "archive") and is_sha(archive_sha256), "invalid origin or archive hash")
    if technical_failure is None:
        _validate_measurements(row, ranks, rare)
    else:
        need(type(technical_failure) is str and bool(technical_failure.strip())
             and ranks is None and rare is None, "technical stop cannot contain measurement results")
    return dict(plan_sha256=plan["plan_sha256"], row=deepcopy(row), archive_sha256=archive_sha256,
                ranks=deepcopy(ranks), rare=deepcopy(rare), technical_failure=technical_failure,
                origin=origin)


def _validate_record(plan, receipt, row, origin, trusted_records):
    fields(receipt, ("plan_sha256", "row", "archive_sha256", "ranks", "rare", "technical_failure",
                     "origin"), "invalid result envelope")
    need(receipt["plan_sha256"] == plan["plan_sha256"] and digest(receipt["row"]) == digest(row),
         "result changed, missing, reordered or issued to the wrong slot")
    expected = record(plan, row["slot"], receipt["archive_sha256"], receipt["ranks"],
                      receipt["technical_failure"], rare=receipt["rare"], origin=origin)
    seal = digest(receipt)
    need(seal == digest(expected), "result changed, missing, reordered or issued to the wrong slot")
    if origin == "archive":
        need(trusted_records.get(row["attempt_id"]) == seal, "record differs from verified archive index")
    return seal


def _metrics(baseline, candidate, aa):
    metrics = {}
    for pop in POPS:
        for clock in CLOCKS:
            a, b = baseline[pop][clock], candidate[pop][clock]
            metric = dict(baseline_ns=a, candidate_ns=b, delta_ns=b - a)
            if aa:
                metric["within_5_percent"] = 20 * abs(b - a) <= a
            metrics[f"{pop}/{clock}"] = metric
    return metrics


def evaluate(plan, records, trusted_records=None):
    """Rebuild each outcome from ordered evidence and return eligible comparisons."""
    validate_plan(plan)
    need(type(records) is list and all(type(r) is dict for r in records), "records must be an ordered list")
    origins = {r.get("origin") for r in records if isinstance(r.get("origin"), str)}
    need(len(origins) <= 1, "archive and simulated evidence cannot be mixed")
    # An empty frozen archive index still identifies an archival replay from its beginning.
    origin = next(iter(origins), "archive" if trusted_records is not None else "simulated")
    if origin == "archive":
        need(plan["calibration_sha256"] is not None, "archive replay needs pinned calibration")
        need(type(trusted_records) is dict and len(trusted_records) == len(records)
             and all(is_sha(v) for v in trusted_records.values()), "incomplete trusted archive index")
    else:
        need(origin == "simulated" and trusted_records is None, "unexpected origin or archive index")

    attempts, effects = [], []
    archives, aa_failed = set(), set()
    aa_passes = dict.fromkeys(CELLS, 0)
    comparison_rows = {}
    pending = None
    technical_stop = None
    consumed = 0

    for row in plan["slots"]:
        activity = dict(row)
        attempts.append(activity)
        mode, policy = row["mode"], row["policy"]
        cell = (policy, mode)
        phase = row["phase"]

        if technical_stop is not None:
            activity.update(status="withheld", reason="prior_technical_stop")
            continue
        if phase == "aa" and cell in aa_failed:
            activity.update(status="withheld", reason="prior_aa_miss")
            continue
        if phase == "comparison":
            if any((v, mode) in aa_failed for v in POLICIES):
                activity.update(status="withheld", reason="aa_not_admitted")
                continue
            if any(aa_passes[v, mode] != 4 for v in POLICIES):
                activity.update(status="awaiting_aa")
                continue
        if consumed == len(records):
            activity.update(status="unissued")
            if pending is None:
                pending = row["slot"]
            continue

        receipt = records[consumed]
        seal = _validate_record(plan, receipt, row, origin, trusted_records)
        consumed += 1
        archive = receipt["archive_sha256"]
        need(archive not in archives, "archive reused for a different position")
        archives.add(archive)
        activity.update(receipt_sha256=seal, archive_sha256=archive)
        failure = receipt["technical_failure"]
        if failure is not None:
            technical_stop = row["attempt_id"]
            activity.update(status="technical_stop", reason=failure)
            continue

        ranks = receipt["ranks"]
        if receipt["rare"] is not None:
            activity["rare"] = deepcopy(receipt["rare"])
        if phase == "aa":
            checks = _metrics(ranks["A"], ranks["B"], aa=True)
            passed = all(point["within_5_percent"] for point in checks.values())
            activity.update(status="passed" if passed else "aa_miss", p99=checks)
            if passed:
                aa_passes[cell] += 1
            else:
                aa_failed.add(cell)
            continue

        activity.update(status="measured", ranks=deepcopy(ranks))
        key = (mode, row["replicate"])
        pair = comparison_rows.setdefault(key, {})
        pair[policy] = receipt
        if set(pair) == set(POLICIES):
            base, candidate = pair["B"], pair["E"]
            effects.append(dict(mode=mode, replicate=row["replicate"], order=row["order"],
                                process_order=["B", "E"] if row["replicate"] == 1 else ["E", "B"],
                                attempts={v: pair[v]["row"]["attempt_id"] for v in POLICIES},
                                p99={arm: _metrics(base["ranks"][arm], candidate["ranks"][arm], aa=False)
                                     for arm in ARMS},
                                rare={v: deepcopy(pair[v]["rare"]) for v in POLICIES}
                                if mode == "c1" else None))

    need(consumed == len(records), "results after stop or outside the eligible roster")
    return dict(plan_sha256=plan["plan_sha256"], origin=origin, attempts=attempts, effects=effects,
                aa={f"{v}-{m}": dict(passed=aa_passes[v, m], failed=(v, m) in aa_failed)
                    for v, m in CELLS},
                comparison_complete={m: sum(e["mode"] == m for e in effects) == 2 for m in MODES},
                technical_stop=technical_stop, next_offline_slot=pending,
                qualification=False, execution_authorized=False)


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        need(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def _read(path):
    return json.loads(path.read_bytes(), object_pairs_hook=_unique_pairs)


def _write(path, value):
    data = (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
            + "\n").encode("utf-8")
    if path is None:
        print(data.decode("utf-8"), end="")
    else:
        with path.open("xb") as stream:
            stream.write(data)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("preview", "register"):
        create = sub.add_parser(action)
        create.add_argument("scope")
        create.add_argument("--build-sha256", required=True)
        create.add_argument("--calibration-sha256")
        create.add_argument("--source", type=Path, action="append", default=[])
        if action == "register":
            create.add_argument("output", type=Path)
    replay = sub.add_parser("evaluate")
    replay.add_argument("plan", type=Path)
    replay.add_argument("records", type=Path)
    replay.add_argument("--trusted-index", type=Path)
    replay.add_argument("--expected-index-sha256")
    replay.add_argument("--expected-plan-sha256")
    replay.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.action != "evaluate":
            sources = {path.resolve().relative_to(ROOT).as_posix(): file_sha(path)
                       for path in [HERE, *args.source]}
            plan = make_plan(args.scope, file_sha(ROOT / PROTOCOL), args.build_sha256,
                             sources, args.calibration_sha256)
            _write(getattr(args, "output", None), plan)
            return
        plan = _read(args.plan)
        validate_plan(plan)
        trusted = None
        if args.trusted_index:
            need(args.expected_plan_sha256 == plan.get("plan_sha256"), "unanchored archive registration")
            need(is_sha(args.expected_index_sha256)
                 and file_sha(args.trusted_index) == args.expected_index_sha256,
                 "unanchored or changed trusted index")
            trusted = _read(args.trusted_index)
            need(type(trusted) is dict, "invalid trusted index")
        else:
            need(args.expected_index_sha256 is None and args.expected_plan_sha256 is None,
                 "missing archive index")
        _write(args.out, evaluate(plan, _read(args.records), trusted))
    except (OSError, ValueError, TypeError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
