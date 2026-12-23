"""Verify the staggered §191 D1 BAAB supplement and preserve both histories."""
import argparse
import json
from pathlib import Path

from d1_compare import append_arm, check, scheduler, verify_sequential
from d1_verify import duration_rows
from d1_supplement import configurations, read, sha


# The original XOR selects 128 B util_50 and 4 KiB at C1 and util_80.
EXPECTED = {"128-util_50": (128, 50), "4096-inflight_1": (4096, 0), "4096-util_80": (4096, 80)}
KINDS = {"placement", "observer"}


def validate_schedule(design, rates, cpu, other, *, missing_order):
    check(len(design) == 24, "expected exactly six supplemented quartets")
    paths = {}
    groups = set()
    for start in range(0, len(design), 4):
        rows = design[start:start+4]
        key, kind, _ = rows[0]["path"].split("/")
        check(key in EXPECTED and kind in KINDS and (key, kind) not in groups, "unexpected profile")
        groups.add((key, kind))
        size, _ = EXPECTED[key]
        a, b = configurations(kind, cpu, other)
        expected = (b, a, a, b) if missing_order else (a, b, b, a)
        for i, (row, (target, observed)) in enumerate(zip(rows, expected), 1):
            path = f"{key}/{kind}/{i}"
            check(row == dict(path=path, kind=kind, size=size, rate=rates[key],
                              cpu=target, sampled=observed), "wrong order, rate or configuration")
            paths[path] = row
    check(groups == {(key, kind) for key in EXPECTED for kind in KINDS}, "missing profile")
    return paths


def match_arm(root, design, attempts):
    path = root / "controls" / design["path"]
    r = read(path / "receipt.json")
    check((r["role"], r["payload_bytes"], r["offered_ops_per_sec"], r["samples"], r["warmup"])
          == ("b74", design["size"], design["rate"], 25000, 4000), "changed workload")
    raw = read(path / "rows.json")
    check((raw["payload_bytes"], raw["rate"], raw["samples"], raw["warmup"], raw["seed"], raw["keys"],
           raw["mutations"], len(raw["rows"])) == (
          design["size"], design["rate"], 25000, 4000, 75007, 271, 271, 25000), "changed raw workload")
    duration_rows(raw, size=design["size"], rate=design["rate"], count=25000, warmup=4000)
    check(Path(r["command"][3]).parent.name == "build", "unexpected binary directory")
    append_arm(attempts, r, {"cpu": design["cpu"]})
    observed = scheduler(path, r)
    check(observed["sampled"] == design["sampled"], "observed configuration drift")
    return dict(observed, path=design["path"], receipt_sha256=sha(path / "receipt.json"),
                raw_sha256=r["rows_sha256"], scheduler_sha256=sha(path / "scheduler.json"))


def effects(rows, a, b):
    ratios = []
    for pair in (rows[:2], rows[2:]):
        states = {(r["cpu"], r["sampled"]): r for r in pair}
        check(set(states) == {a, b}, "different matched pair")
        first, second = states[a], states[b]
        ratios.append(dict(p99_ratio=second["p99_ns"] / first["p99_ns"],
                           issue_lag_delta_ns=second["lag_ns"] - first["lag_ns"],
                           dispatch_delta_ns=second["dispatch_ns"] - first["dispatch_ns"],
                           involuntary_delta=second["involuntary"] - first["involuntary"]))
    return ratios


def analyze(original, supplement):
    prior = read(original / "protocol.json")
    plan = read(original / "local-d1-repeat/plan.json")
    old_end = read(original / "protocol-end.json")
    meta = read(supplement / "protocol.json")
    end = read(supplement / "finished.json")
    build = original / "build"
    build_sha = read(build / "build.json")["binaries"]["b74"]["sha256"]
    check(sha(build / "build.json") == plan["build_receipt_sha256"]
          == prior["previous_build_manifest_sha256"] == meta["build_receipt_sha256"]
          and sha(build / "b74") == build_sha, "different build")
    protocol_path = supplement / "protocol.json"
    old_design = original / "controls/design.json"
    new_design = supplement / "design.json"
    check(meta["sequence"] == "BAAB" and meta["original_sequence"] == "ABBA"
          and not meta["release_eligible"] and not end["release_eligible"]
          and meta["original_protocol_sha256"] == sha(original / "protocol.json")
          and meta["original_design_sha256"] == sha(old_design)
          and meta["original_end_sha256"] == sha(original / "protocol-end.json")
          and meta["original_plan_sha256"] == sha(original / "local-d1-repeat/plan.json")
          and meta["current_machine_id_sha256"] == plan["machine_id_sha256"]
          and meta["source_sha256"] == sha(Path(__file__).with_name("d1_supplement.py"))
          and meta["observer_source_sha256"] == sha(Path(__file__).with_name("d1_observe.py"))
          and meta["design_sha256"] == sha(new_design) and end["protocol_sha256"] == sha(protocol_path)
          and old_end["control_receipts"] == 48 and end["completed"] == 24
          and end["final_free_bytes"] >= 64 * 1024**2, "supplement provenance")
    cpu, other = (prior[k] for k in ("cpu", "other_cpu"))
    rates = {key: read(original / "local-d1-repeat/primary" / key / "pairs.json")["saturation_ops_per_sec"]
             * percent // 100 for key, (_, percent) in EXPECTED.items()}
    new_paths = validate_schedule(read(new_design), rates, cpu, other, missing_order=True)
    old_paths = validate_schedule([row for row in read(old_design) if row["path"].split("/")[0] in EXPECTED],
                                  rates, cpu, other, missing_order=False)
    check({f.parent.relative_to(supplement / "controls").as_posix()
           for f in (supplement / "controls").rglob("receipt.json")} == set(new_paths),
          "unexpected receipts")
    previous, current = [], []
    details = {}
    for key in EXPECTED:
        for kind in sorted(KINDS):
            group = f"{key}/{kind}"
            paths = [f"{group}/{i}" for i in range(1, 5)]
            a, b = configurations(kind, cpu, other)
            old = [match_arm(original, old_paths[path], previous) for path in paths]
            new = [match_arm(supplement, new_paths[path], current) for path in paths]
            details[group] = dict(rate=rates[key], original=old, supplemental=new,
                                  original_abba=effects(old, a, b), supplemental_baab=effects(new, a, b))
    verify_sequential(previous, prior["clock_before"]["unix_ns"], old_end["clock_after"]["unix_ns"])
    verify_sequential(current, max(old_end["clock_after"]["unix_ns"], meta["start_unix_ns"]), end["end_unix_ns"])
    check(len({x[2] for x in current}) == len(current) == 24, "duplicate process")
    current_boot = meta["current_boot_id_sha256"]
    return dict(original_order="ABBA", supplemental_order="BAAB", same_boot=current_boot == plan["boot_id_sha256"],
                staggered=True, profiles=details, release_eligible=False, qualified_L=None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", type=Path)
    parser.add_argument("supplement", type=Path)
    args = parser.parse_args()
    print(json.dumps(analyze(args.original, args.supplement), indent=2, allow_nan=False))
