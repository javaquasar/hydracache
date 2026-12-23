"""Offline rehearsal of publication dependencies. Every output is model-only."""
import argparse
import csv
from copy import deepcopy
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
import re

FAMILIES = {"read": (2, 0, 300_000), "write": (3, 4, 500_000),
            "conditional": (3, 4, 500_000), "bulk_group": (3, 4, 1_000_000)}
LOADS = ("inflight_1", "util_50", "util_80")
LAYOUTS = {"B4": (200, 500, 1000), "D4": (None,)}
KEYS = ("emulated_rtt_us", "family", "endpoint", "payload_bytes", "load_point")
NS = ("local_p99_ns", "idle_rtt_p99_ns", "fsync_p99_ns", "member_p99_ns")
CELL_FIELDS = set(KEYS + NS + ("samples",))
RECEIPT_FIELDS = {"layout", "provenance", "source_commit", "build_sha256",
                  "clean_source", "owner_approved", "measurement_state", "cells"}
BUNDLE_FIELDS = {"closure", "owner_accepted", "B4", "D4", "receipt_sha256"}


def digest(value):
    """Hash the canonical serialization of a model payload."""
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(raw.encode("utf-8")).hexdigest()


def is_hex(value, length):
    return type(value) is str and re.fullmatch(rf"[0-9a-f]{{{length}}}", value) is not None


def exact(value, fields):
    return type(value) is dict and set(value) == fields


def expected_cells(layout):
    return set(product(LAYOUTS[layout], FAMILIES, ("owner", "non_owner"), (128, 4096), LOADS))


def cell_key(row):
    return tuple(row[key] for key in KEYS)


def valid_values(row):
    return ((row["emulated_rtt_us"] is None or type(row["emulated_rtt_us"]) is int)
            and all(type(row[k]) is str for k in ("family", "endpoint", "load_point"))
            and type(row["payload_bytes"]) is int
            and all(type(row[k]) is int and row[k] > 0 for k in NS)
            and type(row["samples"]) is int and row["samples"] >= 10_000)


def limit(row):
    hops, flushes, extra = FAMILIES[row["family"]]
    return (row["local_p99_ns"] + (hops + (row["endpoint"] == "non_owner")) * row["idle_rtt_p99_ns"]
            + flushes * row["fsync_p99_ns"] + extra)


def measure(layout, record):
    findings = []
    summary = dict(expected_cells=len(expected_cells(layout)), supplied_cells=None,
                   budget_misses=None, computed_state="incomplete")
    if not exact(record, RECEIPT_FIELDS):
        return summary, ["receipt_shape"]
    if type(record["layout"]) is not str or record["layout"] != layout:
        findings.append("receipt_layout")
    if record["provenance"] in ("synthetic", "diagnostic"):
        findings.append("non_release_provenance")
    elif record["provenance"] != "modeled_qualification":
        findings.append("unknown_provenance")
    if not is_hex(record["source_commit"], 40) or not is_hex(record["build_sha256"], 64):
        findings.append("source_or_build_identity")
    if record["clean_source"] is not True:
        findings.append("source_cleanliness")
    if record["owner_approved"] is not True:
        findings.append("owner_measurement_approval")
    cells = record["cells"]
    if type(cells) is not list:
        return summary, [*findings, "matrix_type"]
    summary["supplied_cells"] = len(cells)
    if any(not exact(row, CELL_FIELDS) or not valid_values(row) for row in cells):
        return summary, [*findings, "cell_shape_or_types"]
    keys = [cell_key(row) for row in cells]
    if set(keys) != expected_cells(layout) or len(keys) != len(set(keys)):
        return summary, [*findings, "matrix_keys"]
    if any(row["emulated_rtt_us"] is not None and
           row["idle_rtt_p99_ns"] < 900 * row["emulated_rtt_us"] for row in cells):
        findings.append("impossible_idle_floor")
    misses = sum(row["member_p99_ns"] > limit(row) for row in cells)
    state = "failed" if misses else "passed"
    summary.update(budget_misses=misses, computed_state=state)
    if misses:
        findings.append("absolute_budget_miss")
    if type(record["measurement_state"]) is not str or record["measurement_state"] != state:
        findings.append("claimed_measurement_state")
    return summary, findings


def assess(bundle):
    """Test hypothetical completeness while retaining the real publication block."""
    output = dict(scope="publication_model_only", publishable=False, release_eligible=False,
                  current_publication_blockers=["runner_registers_diagnostic",
                                                "fixture_replay_publishable_false",
                                                "runner_rejects_diagnostic_fixture_profile"],
                  hypothetical_complete=False, matrices={}, model_findings=[])
    findings = output["model_findings"]
    if not exact(bundle, BUNDLE_FIELDS):
        findings.append("bundle_shape")
        return output
    receipts = bundle["receipt_sha256"]
    if not exact(receipts, {"B4", "D4"}):
        findings.append("receipt_hash_inventory")
        receipts = {}
    for layout in LAYOUTS:
        record = bundle[layout]
        summary, problems = measure(layout, record)
        output["matrices"][layout] = summary
        findings.extend(f"{layout}/{reason}" for reason in problems)
        expected = receipts.get(layout)
        try:
            matches = is_hex(expected, 64) and digest(record) == expected
        except (ValueError, TypeError):
            matches = False
        if not matches:
            findings.append(f"{layout}/receipt_hash")
    if receipts and receipts["B4"] == receipts["D4"]:
        findings.append("reused_receipt_hash")
    if all(type(bundle[k]) is dict for k in LAYOUTS) and any(
            bundle["B4"].get(k) != bundle["D4"].get(k) for k in ("source_commit", "build_sha256")):
        findings.append("cross_layout_source_or_build")
    if bundle["owner_accepted"] is not True:
        findings.append("owner_closure_acceptance")
    if type(bundle["closure"]) is not str or bundle["closure"] != "accepted_multi_host":
        findings.append("closure_state_for_release")
    output["hypothetical_complete"] = not findings
    return output


def example():
    model = dict(closure="accepted_multi_host", owner_accepted=True, receipt_sha256={})
    for layout in LAYOUTS:
        cells = []
        for key in sorted(expected_cells(layout)):
            row = dict(zip(KEYS, key, strict=True))
            row.update(local_p99_ns=100_000, idle_rtt_p99_ns=(row["emulated_rtt_us"] or 200)*1000, fsync_p99_ns=50_000, samples=10_000)
            row["member_p99_ns"] = limit(row)
            cells.append(row)
        model[layout] = dict(layout=layout, provenance="modeled_qualification", source_commit="a"*40,
                             build_sha256="b"*64, clean_source=True, owner_approved=True,
                             measurement_state="passed", cells=cells)
        model["receipt_sha256"][layout] = digest(model[layout])
    return model


def cases():
    cases = {"model_complete_at_limits": example()}
    mutations = (
        ("missing_B4_cell", "B4", lambda r: r["cells"].pop()),
        ("duplicate_D4_cell", "D4", lambda r: r["cells"].__setitem__(1, deepcopy(r["cells"][0]))),
        ("D4_emulated", "D4", lambda r: r["cells"][0].update(emulated_rtt_us=200)),
        ("miss_by_1_ns", "B4", lambda r: r["cells"][0].update(member_p99_ns=limit(r["cells"][0])+1)),
        ("impossible_RTT", "B4", lambda r: r["cells"][-1].update(idle_rtt_p99_ns=200000)),
        ("synthetic", "B4", lambda r: r.update(provenance="synthetic")),
        ("diagnostic", "D4", lambda r: r.update(provenance="diagnostic")),
        ("dirty", "B4", lambda r: r.update(clean_source=False)),
        ("other_build", "D4", lambda r: r.update(build_sha256="c"*64)),
        ("other_commit", "D4", lambda r: r.update(source_commit="c"*40)),
        ("no_measurement_approval", "D4", lambda r: r.update(owner_approved=False)),
        ("bool_numeric", "B4", lambda r: r["cells"][0].update(member_p99_ns=True)),
        ("too_few_samples", "D4", lambda r: r["cells"][0].update(samples=9_999)),
    )
    for name, layout, mutate in mutations:
        model = example()
        mutate(model[layout])
        model["receipt_sha256"][layout] = digest(model[layout])
        cases[name] = model
    cases["other_receipt_hash"] = example()
    cases["other_receipt_hash"]["receipt_sha256"]["D4"] = "0"*64
    cases["open_budget"] = dict(example(), closure="open")
    cases["only_single_host_accepted"] = dict(example(), closure="accepted_single_host")
    cases["no_owner_closure_acceptance"] = dict(example(), owner_accepted=False)
    return cases


def export(dest):
    report = {name: assess(case) for name, case in cases().items()}
    assert all(row["publishable"] is False and row["release_eligible"] is False for row in report.values())
    with (dest/"publication-results.json").open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(report, stream, indent=2, sort_keys=True)
        stream.write("\n")
    with (dest/"publication-results.csv").open("x", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("case", "scope", "hypothetical_complete", "publishable", "release_eligible", "model_findings"))
        for name, row in report.items():
            writer.writerow((name, row["scope"], row["hypothetical_complete"], row["publishable"],
                             row["release_eligible"], " | ".join(row["model_findings"])))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    export(parser.parse_args().destination)

