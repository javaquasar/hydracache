"""Bind the quarter-rate native registration to §161 keys and absolute times."""
from copy import deepcopy
from fractions import Fraction
import hashlib
from pathlib import Path
import sys

LAB = Path(__file__).resolve().parent.parent
if str(LAB) not in sys.path:
    sys.path.insert(0, str(LAB))

from audit import historical_schedule as historical
from audit.local_audit import MAP, check, map_digest, sha


FULL_RATE = 1745.185762579507
RATE = FULL_RATE / 4
TIMEOUT = 360
FORWARD = "ABBABAAB"
REVERSE = "BAABABBA"
ORDERS = (FORWARD, REVERSE)
WARMUP = 1024
MEASUREMENT = 12288

# Independent calculations made from the frozen §161 inputs before registration.
PINNED_SCHEDULES = {
    FORWARD: "1d8a5cfa950ed74b3ee1badd8eae7d2bb670361be77ae0b2806fd3828f9e439c",
    REVERSE: "23f263719c97aea962d8abcad86e58534b870843d139ecb8a16eca94adcb7f19",
}
PINNED_DEADLINES = "143192b1711b2beaa01f310c7805bd91edd87472586fdea46f647dca22fb51ef"


def deadline_ns(index):
    return round(Fraction.from_float(index / RATE) * 10**9)


def rows_sha256(sequence):
    return hashlib.sha256("".join(f"{value}\n" for value in sequence).encode("ascii")).hexdigest()


def timing(timeout=TIMEOUT):
    duration = 8 * (deadline_ns(WARMUP - 1) + deadline_ns(MEASUREMENT - 1))
    check(timeout == TIMEOUT and duration < timeout * 10**9, "unregistered timeout or schedule cannot fit")
    pin = rows_sha256(deadline_ns(i) for i in range(MEASUREMENT))
    check(pin == PINNED_DEADLINES, "quarter-rate deadline pin")
    return dict(schedule_ns=duration, measurement_deadlines_sha256=pin,
                formula="round(Fraction.from_float(id / rate) * 10**9)")


def derive(root161, order):
    original, slots, label, archive = historical.verified_previous(root161, "off", order, "full")
    check(order in ORDERS and len(slots) == MEASUREMENT and len(original["blocks"]) == 16,
          "historical schedule shape")
    check(original["map_sha256"] == map_digest(original) == MAP and
          original["leader_slot"] == 2 and original["quickack_variant"] == "E" and
          len(original["owners"]) == 271, "historical owners")
    ordered = [{field: slot[field] for field in historical.SLOT} for slot in slots]
    blocks, plans, deadlines = [], {}, {}
    for index, row in enumerate(original["blocks"]):
        expected = deepcopy(historical.rust_block(row))
        name = expected["name"]
        source = original["plans"][name]
        dispatch = expected["dispatch"]
        count = expected["count"]
        check(count == (MEASUREMENT if index % 2 else WARMUP) and
              dispatch["label"] == order[index // 2] and
              dispatch["rate"] == FULL_RATE and dispatch["namespace_isolated"] is True,
              "wrong historical dispatch")
        selected = ordered[:count]
        check(sha(historical.compact([historical.rust_block(expected), selected])) ==
              source["schedule_sha256"], "old schedule pin")
        dispatch.update(namespace_isolated=False, observation_sensors="off", stage="aa",
                        server_request_events_observed=False, sdk_request_stages_observed=False,
                        rate=RATE)
        dispatch["arm"]["marked"] = False
        digest = sha(historical.compact([historical.rust_block(expected), selected]))
        blocks.append(expected)
        plans[name] = dict(source, schedule_sha256=digest)
        deadlines[name] = deadline_ns(count - 1)
    schedules = {name: plan["schedule_sha256"] for name, plan in plans.items()}
    check(rows_sha256(schedules.values()) == PINNED_SCHEDULES[order],
          "quarter-rate schedule pin")
    return original, blocks, plans, dict(schedules=schedules, deadlines_ns=deadlines,
                                         old_case=label, prior_archive=archive)


def binding(ref, root161, spec):
    original, blocks, plans, result = derive(root161, spec["order"])
    for key in ("leader_slot", "owners", "roster", "cpu", "quickack_variant", "schema_version"):
        check(ref[key] == original[key], "changed registered " + key)
    check(ref["map_sha256"] == map_digest(ref) == MAP, "different map")
    check(ref["blocks"] == blocks and ref["plans"] == plans, "native quarter schedule differs")
    check(result["schedules"] == spec["schedules"], "registered quarter schedule differs")
    return result
