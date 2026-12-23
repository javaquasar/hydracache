"""Offline-only §188 controller. Its output cannot be used as an OD-7 receipt."""

import argparse
import json
import math
import os
from fractions import Fraction
from pathlib import Path

from i5_common import (
    ACTIVE_LIMIT, LEVELS, LOADS, MIN_SAMPLES, SECOND, SIZES, SLOT_LIMIT,
    Evidence, bind, digest, need, ratio_json, same_fields, uint,
    validate_registration,
)
from i5_native import phase_report, profile_for
from i5_pair import background_report, d1_report, journal_report, r9_summary

INPUT_ERRORS = (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, EOFError)
FRACTIONS = {"util_50": Fraction(1, 2), "util_80": Fraction(4, 5)}
CANONICAL = "write-128-util_50"


def _rate_json_matches(value, rate):
    return type(value) in (float, int) and math.isfinite(value) and math.isclose(
        value, float(rate), rel_tol=2e-15, abs_tol=0,
    )


def saturation_report(evidence, profile, samples):
    size = profile["payload_bytes"]
    best = None
    rungs = []
    previous_end = 0
    previous_local_end = 0
    for workers in LEVELS:
        label = f"saturation-{workers}"
        level = evidence.read(f"i5-native/{size}-{label}/level.json")
        # A refused rung remains in the raw native archive. The current native
        # producer withholds the accepted saturation until separately admitted.
        need(level["decision"] not in ("read_refused", "invalid"),
             f"ladder stopped at {workers}: {level['decision']}; no admitted replacement")
        observed = phase_report(evidence, profile, label, max(samples, workers * 8), workers)
        same_fields(level, {"workers": workers, "planned": observed["planned"],
                            "released": observed["released"], "admitted": observed["admitted"],
                            "completed": observed["successful"], "failures": 0,
                            "service_elapsed_ns": observed["drained_elapsed_ns"],
                            "peak_active": observed["peak_active"]}, "native ladder level")
        start = uint(level["started_ns"], "ladder start")
        end = uint(level["ended_ns"], "ladder end")
        need(previous_end <= start < end and end - start >= observed["drained_elapsed_ns"]
             and previous_local_end <= observed["clock_start_ns"], "stale/overlapping ladder levels")
        previous_end = end
        previous_local_end = observed["clock_start_ns"] + observed["drained_elapsed_ns"]
        rate = Fraction(observed["successful"] * SECOND, observed["drained_elapsed_ns"])
        need(_rate_json_matches(level["ops_per_sec"], rate), "native ladder rate disagrees with completions")
        if best is not None and rate < best[1] * Fraction(105, 100):
            decision = "below_gain"
        else:
            best = (workers, rate)
            decision = "last_level" if workers == LEVELS[-1] else "continue"
        same_fields(level, {"decision": decision}, "exact ladder decision")
        rungs.append({"workers": workers, "elapsed_ns": observed["drained_elapsed_ns"],
                      "n": observed["successful"], "decision": decision, "ops_per_sec": ratio_json(rate)})
        if decision != "continue":
            break
    accepted = evidence.read(f"i5-native/{size}-saturation.json")
    same_fields(accepted, {"profile": profile, "workers": best[0]}, "accepted saturation")
    need(_rate_json_matches(accepted["ops_per_sec"], best[1]), "stale accepted saturation rate")
    return best[1], {"rungs": rungs, "workers": best[0], "ops_per_sec": ratio_json(best[1]),
                     "search_limit_reached": rungs[-1]["decision"] == "last_level",
                     "absolute_end_ns": previous_local_end}


def _observe(cell, name, operation):
    try:
        return operation()
    except INPUT_ERRORS as error:
        cell["missing"][name] = str(error)
        return None


def _result(scope=None, registration=None):
    return {"schema_version": 1, "output_kind": "i5_diagnostic", "scope": scope,
            "registration_id": registration, "release_eligible": False, "member_rtt_qualified": False,
            "od7_closure": "open", "cells": {}, "problems": {}, "input_sha256": {}}


def _row():
    return {"status": "incomplete", "observation": None, "d1": None, "r9_idle": None,
            "r9_loaded": None, "background": None, "journal": None, "budget_ns": None,
            "margin_ns": None, "shortfall_ns": None, "verdict": None, "missing": {}}


def _canonical_background(evidence, registration, loaded):
    saturation = evidence.read("write-128-saturation.json")
    bind(saturation, registration, "canonical write saturation")
    same_fields(saturation, {"operation": "write", "route": "owner", "payload_bytes": 128,
                             "fresh": True, "complete": True}, "canonical write saturation")
    digest(saturation["evidence_sha256"], "canonical write saturation evidence")
    completed = uint(saturation["completed"], "write ladder completions")
    elapsed = uint(saturation["elapsed_ns"], "write ladder elapsed")
    need(completed > 0 and elapsed > 0, "missing write saturation measurement")
    pair = evidence.read(f"background/{CANONICAL}.json")
    return background_report(pair, registration, CANONICAL, loaded,
                             Fraction(completed * SECOND, 2 * elapsed))


def analyze(evidence, diagnostic_only=False):
    result = _result()
    result["cells"] = {f"{size}-{load}": _row() for size in SIZES for load in LOADS}
    try:
        registration = evidence.read("registration.json")
        validate_registration(registration)
        result["scope"] = registration["scope"]
        result["registration_id"] = registration["registration_id"]
        # The scope supplied by import mode can only restrict a registration.
        if diagnostic_only:
            result["scope"] = "diagnostic"
        samples = uint(registration["samples_per_cell"], "sample registration")
        need(MIN_SAMPLES <= samples <= SLOT_LIMIT, "cell sample registration outside 10000..100000")
        diagnostic = evidence.read("i5-native/diagnostic.json")
        same_fields(diagnostic, {"schema_version": 1, "run_id": registration["registration_id"],
                                 "emulated_rtt_us": 200, "output_kind": "i5_diagnostic",
                                 "release_eligible": False}, "native run identity")
        if diagnostic["failure"] is not None:
            result["problems"]["native_run"] = diagnostic["failure"]
    except INPUT_ERRORS as error:
        result["problems"]["registration"] = str(error)
        for cell in result["cells"].values():
            cell["missing"]["registration"] = str(error)
        result["input_sha256"] = evidence.files
        return result

    shared = {"missing": {}}
    journal = _observe(shared, "journal/fsync", lambda: journal_report(
        evidence.read("journal.json"), registration))
    idle = _observe(shared, "R9 idle", lambda: r9_summary(
        evidence.read("r9/idle.json"), registration, "idle"))
    canon = _observe(shared, "R9 canonical under-load", lambda: r9_summary(
        evidence.read(f"r9/{CANONICAL}.json"), registration, CANONICAL))
    if canon is not None:
        canonical_background = _observe(shared, "canonical paired background", lambda:
                                        _canonical_background(evidence, registration, canon))
        if idle is not None and (canon["run"] == idle["run"] or
                                 canon["evidence_sha256"] == idle["evidence_sha256"]):
            shared["missing"]["R9 canonical under-load"] = "canonical window aliases idle"
    else:
        canonical_background = None
    result["canonical_background"] = canonical_background
    result["ladders"] = {}
    seen_runs = {item["run"] for item in (idle, canon) if item is not None}
    seen_hashes = {item["evidence_sha256"] for item in (idle, canon) if item is not None}
    loaded_rows = {}
    aliases = set()
    for size in SIZES:
        for load in LOADS:
            key = f"{size}-{load}"
            cell = result["cells"][key]
            profile = f"read-{key}"
            loaded = _observe(cell, "R9 under-load", lambda: r9_summary(
                evidence.read(f"r9/{profile}.json"), registration, profile))
            loaded_rows[key] = loaded
            if loaded is not None:
                if loaded["run"] in seen_runs or loaded["evidence_sha256"] in seen_hashes:
                    aliases.add(key)
                    aliases.update(k for k, other in loaded_rows.items() if other is not None
                                   and (other["run"] == loaded["run"]
                                        or other["evidence_sha256"] == loaded["evidence_sha256"]))
                seen_runs.add(loaded["run"])
                seen_hashes.add(loaded["evidence_sha256"])

    for size in SIZES:
        profile = profile_for(registration, size)
        ladder_state = {"missing": {}}
        saturation = _observe(ladder_state, "fresh ladder", lambda: saturation_report(evidence, profile, samples))
        previous_end = saturation[1]["absolute_end_ns"] if saturation else None
        result["ladders"][str(size)] = saturation[1] if saturation else ladder_state
        for load in LOADS:
            key = f"{size}-{load}"
            cell = result["cells"][key]
            cell["missing"].update(shared["missing"] | ladder_state["missing"])
            if "native_run" in result["problems"]:
                cell["missing"]["native run"] = result["problems"]["native_run"]
            offered = saturation[0] * FRACTIONS[load] if saturation and load in FRACTIONS else None
            if load == "inflight_1" or offered is not None:
                cell["observation"] = _observe(cell, "GET ledger", lambda: phase_report(
                    evidence, profile, load, samples, 1 if offered is None else ACTIVE_LIMIT, offered))
            else:
                cell["missing"]["GET ledger"] = "paced target unavailable without same-size fresh ladder"
            observation = cell["observation"]
            if observation is not None:
                if previous_end is not None and observation["clock_start_ns"] < previous_end:
                    cell["missing"]["GET timeline"] = "cell predates ladder or overlaps previous cell"
                previous_end = max(previous_end or 0,
                                   observation["clock_start_ns"] + observation["drained_elapsed_ns"])
            cell["d1"] = _observe(cell, "D1", lambda: d1_report(
                evidence.read(f"d1/{key}.json"), registration, size, load))
            cell["journal"] = journal
            cell["r9_idle"] = idle
            loaded = loaded_rows[key]
            cell["r9_loaded"] = loaded
            if key in aliases:
                cell["missing"]["R9 under-load"] = "R9 window/evidence ID reused"
            if loaded is not None and (offered is not None or load == "inflight_1"):
                label = f"read-{key}"
                cell["background"] = _observe(cell, "paired profile background", lambda: background_report(
                    evidence.read(f"background/{label}.json"), registration, label, loaded, offered))
            if result["scope"] != "synthetic":
                cell["missing"]["R9 provenance"] = "local R9 control cannot support a diagnostic budget"
            if not cell["missing"]:
                _arithmetic(cell)
    result["input_sha256"] = evidence.files
    return result


def _arithmetic(cell):
    budget = cell["d1"]["p99_ns"] + 2 * cell["r9_idle"]["p99_ns"] + 300_000
    margin = budget - cell["observation"]["p99_ns"]
    cell.update(status="synthetic_arithmetic", budget_ns=budget, margin_ns=margin,
                shortfall_ns=max(0, -margin), verdict="within_budget" if margin >= 0 else "over_budget")


CONTROL_SATURATION = {128: 10_000, 4096: 5_000}
CONTROL_PLACEMENT = {
    "members": [{"node_id": node, "generation": 1} for node in ("alpha", "beta", "gamma")],
    "leader": {"node_id": "alpha", "term": 7, "epoch": 3},
    "primary": [0] * 91 + [1] * 90 + [2] * 90,
}


def _control_ladder(evidence, profile):
    size = profile["payload_bytes"]
    accepted = evidence.read(f"i5-native/{size}-saturation.json")
    same_fields(accepted, {"profile": profile, "workers": 1, "local_control": True},
                "native control ladder")
    expected = CONTROL_SATURATION[size]
    previous_end = 0
    details = []
    for workers, decision in ((1, "continue"), (2, "below_gain")):
        row = evidence.read(f"i5-native/{size}-saturation-{workers}/level.json")
        same_fields(row, {"workers": workers, "planned": 100, "released": 100, "admitted": 100,
                          "completed": 100, "failures": 0, "decision": decision,
                          "peak_active": workers}, "native control level")
        start = uint(row["started_ns"], "control ladder start")
        end = uint(row["ended_ns"], "control ladder end")
        elapsed = uint(row["service_elapsed_ns"], "control ladder elapsed")
        need(previous_end <= start < end and 0 < elapsed <= end - start, "control ladder timeline")
        previous_end = end
        rate = Fraction(row["completed"] * SECOND, elapsed)
        need(rate == expected and _rate_json_matches(row["ops_per_sec"], rate),
             "control rung disagrees with known test saturation")
        details.append({"workers": workers, "decision": decision, "ops_per_sec": ratio_json(rate)})
    need(_rate_json_matches(accepted["ops_per_sec"], Fraction(expected)),
         "control accepted saturation mismatch")
    return Fraction(expected), details


def native_control(evidence):
    result = _result("native_timer_control")
    result["ladders"] = {}
    if hasattr(evidence, "root") and not (evidence.root / "i5-native").is_dir():
        evidence.direct_native = True
    for size in SIZES:
        for load in LOADS:
            result["cells"][f"{size}-{load}"] = _row()
    try:
        native = evidence.read("i5-native/diagnostic.json")
        same_fields(native, {"output_kind": "i5_local_timer_control", "release_eligible": False,
                             "schema_version": 1, "emulated_rtt_us": 200, "failure": None,
                             "local_control": True}, "native local control")
        result["registration_id"] = digest(native["run_id"], "native control ID")
        registration = {"registration_id": result["registration_id"], "placement": CONTROL_PLACEMENT}
        for size in SIZES:
            profile = profile_for(registration, size)
            ladder = {"missing": {}}
            accepted = _observe(ladder, "control ladder", lambda: _control_ladder(evidence, profile))
            result["ladders"][str(size)] = accepted[1] if accepted else ladder
            for load in LOADS:
                label = f"{size}-{load}"
                cell = result["cells"][label]
                cell["missing"]["provenance"] = "local dummy operations, no admitted I5 evidence"
                cell["missing"].update(ladder["missing"])
                if accepted is None:
                    continue
                rate = accepted[0] * FRACTIONS[load] if load in FRACTIONS else None
                cell["observation"] = _observe(cell, "GET ledger", lambda: phase_report(
                    evidence, profile, load, 101, 1 if rate is None else ACTIVE_LIMIT, rate,
                    native_control=True))
    except INPUT_ERRORS as error:
        result["problems"]["native control"] = str(error)
    result["input_sha256"] = evidence.files
    return result


def import_r9_control(path):
    evidence = Evidence(path.parent)
    observations, missing = {}, {}
    try:
        replay = evidence.read(path.name)
    except INPUT_ERRORS as error:
        return {"status": "incomplete", "reason": str(error), "input_sha256": evidence.files,
                "budget_input_ns": None}
    for state in ("idle", "under_load"):
        try:
            row = replay[state]
            need(row["transport_complete"] is True, row.get("reason", "incomplete transport"))
            same_fields(row, {"state": state, "scope": "local_control", "n": 10002,
                              "rank": 9902, "complete": False, "member_rtt_qualified": False,
                              "release_eligible": False, "budget_input_ns": None}, "local TLS replay")
            observations[state] = dict(n=row["n"], p99_ns=uint(row["p99_ns"], "local R9 p99"),
                                       withheld=row["withheld"])
        except INPUT_ERRORS as error:
            missing[state] = str(error)
    return {"status": "incomplete" if missing else "local_transport_control",
            "observations": observations, "missing": missing, "input_sha256": evidence.files,
            "budget_input_ns": None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path, help="directory containing registration and evidence")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--diagnostic-only", action="store_true", help="withhold even synthetic comparisons")
    mode.add_argument("--native-control", action="store_true", help="replay local timer-only artifacts")
    parser.add_argument("--output", type=Path, help="create a new diagnostic JSON report")
    parser.add_argument("--local-r9-replay", type=Path, help="attach a withheld local R9 transport replay")
    args = parser.parse_args()
    if args.local_r9_replay and not args.native_control:
        parser.error("--local-r9-replay requires --native-control")
    evidence = Evidence(args.bundle)
    report = native_control(evidence) if args.native_control else analyze(evidence, args.diagnostic_only)
    if args.local_r9_replay:
        report["r9_local_control"] = import_r9_control(args.local_r9_replay)
    if args.output is None:
        print(json.dumps(report, indent=2))
    else:
        with args.output.open("x", encoding="utf-8") as file:
            file.write(json.dumps(report, indent=2) + "\n")
            file.flush()
            os.fsync(file.fileno())
    if args.native_control:
        timer_complete = all(cell["observation"] is not None for cell in report["cells"].values())
        r9_complete = report.get("r9_local_control", {}).get("status") != "incomplete"
        return 0 if timer_complete and r9_complete else 2
    return 0 if all(cell["verdict"] is not None for cell in report["cells"].values()) else 2


if __name__ == "__main__":
    raise SystemExit(main())
