"""Reproduce the review failures with refreshed inner and outer model hashes."""
from copy import deepcopy
import campaign208 as m
import d1_208
import independent208


def shift_ladder(group):
    ladder = group["r9"]["ladders"]["128"]
    for rung in ladder["levels"]:
        rung["start_ns"] += 10**10
        rung["end_ns"] += 10**10
    ladder["end_ns"] += 10**10
    for w in group["r9"]["windows"]:
        if w["label"].startswith("read-128-"):
            w["ladder_end_ns"] = ladder["end_ns"]


def split_l(group):
    source = group["cells"][2]["d1"]["calibration"]
    source["saturation_ops_s"] *= 2
    source["target_ops_s"] *= 2
    for item in source["rates"]:
        item["ops_s"] *= 2


def wrong_order(group):
    group["cells"][0]["d1"]["pairs"]["aa"][0]["order"].reverse()


def busy(group):
    phase = group["r9"]["windows"][0]["phases"][2]
    phase["buckets"][0][-1] = [20000000, 16]


def warmup(group):
    w = group["r9"]["windows"][1]
    w["start_ns"] -= 1
    w["phases"][0]["start_ns"] -= 1
    w["background"]["start_ns"] -= 1


def exercise(pilot):
    faults = {}
    for edit in (shift_ladder, split_l, wrong_order, busy, warmup):
        bundle = deepcopy(pilot)
        group = bundle["scenarios"][0]["groups"][0]
        edit(group)
        for c in group["cells"]:
            d1_208.reseal(c["d1"])
            c["receipt"] = m.cell_receipt(group["binding"], c["key"], group["journal"],
                                          c["d1"], group["r9"], c["get_ns"])
        result = m.assess(bundle, m.plan("pilot"), m.seal(bundle))
        m.need(result["status"] == "incomplete" and result["verdict"] is None and
               result["cells"] == [] and result["error"] != "receipt join", edit.__name__)
        try:
            independent208.audit(bundle)
        except ValueError as exc:
            faults[edit.__name__] = dict(primary=result["error"], independent=str(exc))
        else:
            raise AssertionError(edit.__name__)
    return faults
