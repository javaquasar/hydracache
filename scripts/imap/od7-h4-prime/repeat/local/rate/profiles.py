"""Frozen, local-only rate assignments and schedule oracle for §164."""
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


BUILD = "rate01"
FULL = 1745.185762579507
ORDERS = {"forward":"ABBABAAB", "reverse":"BAABABBA"}
RATES = {"full":100, "half":50}
TAGS = ("r01-full-forward", "r02-half-forward", "r03-half-reverse", "r04-full-reverse",
        "r05-half-forward", "r06-full-forward", "r07-full-reverse", "r08-half-reverse")


def read(path):
    return json.loads(path.read_bytes())


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def frequency(percent):
    check(type(percent) is int and percent in (100,50), "unknown load")
    return FULL if percent == 100 else FULL/2


def deadline(i, percent):
    # Rust Duration::from_secs_f64 rounds the f64 quotient to the nearest ns.
    return round(Fraction.from_float(i/frequency(percent))*10**9)


def settings(tag):
    pos = TAGS.index(tag)
    number, name, direction = tag.split("-")
    check(number == f"r{pos+1:02d}", "unregistered number")
    return dict(tag=tag, order=ORDERS[direction], rate_percent=RATES[name],
                rate=frequency(RATES[name]), profile=f"rate-{RATES[name]}-{direction}",
                round=1+pos//2)


def binding(ref, root161, case, actual_slots=None):
    """Derive hashes from historical ordered slots, without changing historical inputs."""
    spec = settings(case["tag"])
    check(all(case[key] == v for key,v in spec.items()), "profile and tag differ")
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
        dispatch["rate"] = spec["rate"]
        check(observed == expected, "native registration differs from profile "+key)
        actual_hash = sha(historical.compact([historical.rust_block(expected),planned]))
        check(ref["plans"][key] == dict(before, schedule_sha256=actual_hash), "changed plan "+key)
        check((full_hash == actual_hash) == (spec["rate_percent"] == 100), "profiles aliased")
        rows.append(dict(name=key, historical=before["schedule_sha256"], full_off=full_hash,
                         actual=actual_hash, final_ns=deadline(len(planned)-1, spec["rate_percent"])))
    if spec["rate_percent"] == 100:
        historical.check_reference(ref,root161,"off",spec["order"],"full",actual_slots)
    return dict(profile=spec["profile"], old_case=ident, prior_archive=pin, windows=rows,
                measured_slots=actual_slots is not None, qualification=False)
