"""Reproduce the model-only §208 evidence. Python standard library, no servers."""
import csv
import gzip
from pathlib import Path
import sys

import campaign208 as m
import d1_208
import historical208
import independent208
import r9_208
import review208


def put(path, data):
    with path.open("xb") as file:
        file.write((m.raw(data) + "\n").encode())


def generate(destination):
    destination.mkdir(parents=True, exist_ok=False)
    for scope in m.PLAN:
        put(destination / f"{scope}-plan.json", m.plan(scope))
        bundle = m.fixture(scope)
        with (destination / f"{scope}.json.gz").open("xb") as f:
            f.write(gzip.compress(m.raw(bundle).encode(), mtime=0))
        put(destination / f"{scope}-seal.json", m.seal(bundle))


def replay(inputs, dest):
    dest.mkdir(parents=True, exist_ok=False)
    d1 = d1_208.export(dest)
    r9 = r9_208.export(dest)
    put(dest / "historical.json", historical208.exercise())
    summaries = dict(mode="offline_synthetic", release_eligible=False, publishable=False,
                     d1_rejected=d1["rejected_models"], r9_cases=len(r9), campaigns={})
    registrations = set()
    rows = []
    for scope, schedule in m.PLAN.items():
        expected = m.strict_loads((inputs / f"{scope}-plan.json").read_bytes())
        m.need(expected == m.plan(scope), "unexpected campaign")
        seal = m.strict_loads((inputs / f"{scope}-seal.json").read_bytes())
        bundle = m.strict_loads(gzip.decompress((inputs / f"{scope}.json.gz").read_bytes()))
        result = m.assess(bundle, expected, seal)
        m.need(result["status"] == "complete" and result["verdict"] == "pass"
               and not result["publishable"] and not result["release_eligible"], result["error"])
        audit = independent208.audit(bundle)
        m.need(len(audit) == len(result["cells"]) == 6 * len(schedule), "independent inventory")
        for other, cell in zip(audit, result["cells"], strict=True):
            m.need(all(cell[k] == v for k, v in other.items()) and len(other) == 9, "independent replay")
            rows.append(dict(scope=scope, **cell))
        put(dest / f"{scope}-second.json", audit)
        put(dest / f"{scope}-result.json", result)
        ids = [b["registration"] for b in expected["groups"]]
        m.need(len(set(ids)) == len(ids) and not registrations.intersection(ids), "registration reuse")
        registrations.update(ids)
        summaries["campaigns"][scope] = dict(groups=len(ids), scenarios=len(bundle["scenarios"]),
            cells=len(audit), matched=len(audit), d1_candidate_samples=150000 * len(audit),
            idle_loaded_windows=len(ids)*8, phases_per_group=24, claims_withheld=sum(
                c["claim_withheld"] for c in result["cells"]))
        if scope == "pilot":
            faults = review208.exercise(bundle)
            summaries["review_faults_rejected"] = faults
        if scope == "reads":
            cases = m.checks(bundle, expected, seal)
            put(dest / "join-controls.json", cases)
            summaries["join_rejected"] = len(cases["rejected"])
    with (dest / "cells.csv").open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    put(dest / "verification.json", summaries)
    print(m.raw(summaries))


if __name__ == "__main__":
    action, *paths = sys.argv[1:]
    if action == "generate":
        generate(*map(Path, paths))
    elif action == "replay":
        replay(*map(Path, paths))
    else:
        raise SystemExit("use generate INPUTS or replay INPUTS RESULTS")
