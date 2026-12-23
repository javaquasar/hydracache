"""Frozen, local-only connection assignments and schedule oracle for §165."""
from copy import deepcopy
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import sys

BASE = Path(__file__).resolve().parent
LAB = BASE.parent
sys.path.insert(0, str(LAB / "audit"))
import historical_schedule as historical
from local_audit import check, map_digest, MAP, sha


BUILD = "conn01"
FULL = 1745.185762579507
ORDERS = {"forward":"ABBABAAB", "reverse":"BAABABBA"}
WIDTHS = {"one":1, "two":2}
TAGS = ("c01-one-forward", "c02-two-forward", "c03-two-reverse", "c04-one-reverse",
        "c05-two-forward", "c06-one-forward", "c07-one-reverse", "c08-two-reverse")


def read(path):
    return json.loads(path.read_bytes())


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def deadline(i):
    return round(Fraction.from_float(i/FULL)*10**9)


def settings(tag):
    pos = TAGS.index(tag)
    number, name, direction = tag.split("-")
    check(number == f"c{pos+1:02d}", "unregistered number")
    width = WIDTHS[name]
    return dict(tag=tag, order=ORDERS[direction], rate_percent=100, connections_per_slot=width,
                rate=FULL, profile=f"connections-{width}-{direction}", round=1+pos//2)


def lanes(slots, width):
    check(type(width) is int and width in (1,2), "unsupported physical connection count")
    result, targets = [], set()
    counts = [[0]*width for _ in range(3)]
    for i, op in enumerate(slots):
        slot = op["endpoint"]
        check(op["id"] == i and op["owner"] == slot and op["operation"] == "get"
              and slot in range(3) and len(op["partitions"]) == 1, "unexpected owner plan")
        lane = sum(counts[slot]) % width
        counts[slot][lane] += 1
        result.append(lane)
        targets.add((op["partitions"][0], lane))
    return counts, result, targets


def binding(ref, root161, case, actual_slots=None):
    """Derive hashes from historical ordered slots, without changing historical inputs."""
    spec = settings(case["tag"])
    check(all(case[key] == v for key,v in spec.items()), "profile and tag differ")
    width = spec["connections_per_slot"]
    check(type(ref["connections_per_slot"]) is int and ref["connections_per_slot"] == width,
          "changed reference connection count")
    base, slots, ident, pin = historical.verified_previous(root161, "off", spec["order"], "full")
    check(len(slots) == 12288 and (actual_slots is None or actual_slots == slots), "different slots")
    check(ref["map_sha256"] == map_digest(ref) == map_digest(base) == MAP, "different map")
    for key in ("leader_slot","owners","roster","cpu","quickack_variant","schema_version"):
        check(base[key] == ref[key], "changed registered "+key)
    check(base["leader_slot"] == 2 and len(ref["owners"]) == 271 and
          ref["quickack_variant"] == "E", "owner control")
    ordered = [{k: s[k] for k in historical.SLOT} for s in slots]
    check(len(ref["blocks"]) == len(base["blocks"]) == len(ref["plans"]) == 16,
          "incomplete local schedule")
    _, _, measured = lanes(ordered, width)
    _, _, warmed = lanes(ordered[:1024], width)
    check(warmed == measured and len(measured) == (271 if width == 1 else 362), "unwarmed partition/lane")
    rows = []
    for i, (original, observed) in enumerate(zip(base["blocks"],ref["blocks"],strict=True)):
        native = historical.rust_block(original)
        expected = deepcopy(native)
        key = native["name"]
        before = base["plans"][key]
        dispatch = expected["dispatch"]
        check(dispatch["rate"] == FULL and dispatch["namespace_isolated"] is True and
              dispatch["label"] == spec["order"][i//2] and
              native["count"] == (1024 if i%2 == 0 else 12288), "wrong full-rate source")
        planned = ordered[:native["count"]]
        check(sha(historical.compact([native,planned])) == before["schedule_sha256"], "old schedule pin")
        dispatch.update(namespace_isolated=False, observation_sensors="off", stage="aa",
                        server_request_events_observed=False, sdk_request_stages_observed=False)
        dispatch["arm"]["marked"] = False
        full_hash = sha(historical.compact([historical.rust_block(expected),planned]))
        dispatch.update(connections_per_slot=width,lane_policy="per-slot-prefix-round-robin")
        check(observed == expected, "native registration differs from profile "+key)
        actual_hash = sha(historical.compact([historical.rust_block(expected),planned]))
        check(ref["plans"][key] == dict(before, schedule_sha256=actual_hash), "changed plan "+key)
        check(full_hash != actual_hash, "missing width in registered digest")
        counts, assigned, targets = lanes(planned, width)
        expected_counts = [347,340,337] if i%2 == 0 else [4125,4081,4082]
        check([sum(x) for x in counts] == expected_counts and all(min(x)>0 for x in counts), "incomplete lanes")
        rows.append(dict(name=key, historical=before["schedule_sha256"], full_off=full_hash, counts=counts,
                         lane_sha256=sha(historical.compact(assigned)), targets=len(targets),
                         actual=actual_hash, final_ns=deadline(len(planned)-1)))
    return dict(profile=spec["profile"], old_case=ident, prior_archive=pin, windows=rows,
                measured_slots=actual_slots is not None, qualification=False)
