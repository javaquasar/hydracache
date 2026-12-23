"""Bind native owner GETs to independently verified D1 rows. Linux, local evidence only."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

from d1_210 import bind_cell, inspect_campaign

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local189"))
from join import join, sealed
from d1_verify import check, LOADS


def checked_json(path, expected):
    raw = path.read_bytes()
    check(hashlib.sha256(raw).hexdigest() == expected, "untrusted inventory")
    return json.loads(raw)


def snapshot(roots, manifest):
    for root in roots.values():
        check(root.is_dir() and not root.is_symlink(), "invalid evidence root")
        check(not any(p.is_symlink() for p in root.rglob("*")), "link in evidence")
    sealed(roots, manifest)


def bind_group(group, campaign, native, manifest, machine, boot):
    """Inputs come from the raw readers below, never from an imported summary."""
    sizes = group["sizes"]
    registration = group["registration_sha256"]
    check(native["registration_sha256"] == native["r9"]["registration_sha256"] == registration
          and native["release_eligible"] is False, "registration mismatch")
    keys = {f"{size}-{load}" for size in sizes for load in LOADS}
    check(set(native["cells"]) == keys and set(native["ladders"]) == set(map(str, sizes)),
          "missing or extra GET key or ladder")
    check(manifest["d1/completed.json"] == group["completed_sha256"], "foreign campaign")
    cells = {}
    for key in sorted(keys):
        row = native["cells"][key]
        get = row["get"]
        size = key.split("-")[0]
        cell = bind_cell(campaign, key, completed_sha256=group["completed_sha256"],
                         machine_id_sha256=machine, boot_id_sha256=boot)
        ref = cell["reference"]
        check(ref["compact_sha256"] == manifest[f"d1/{key}.json.gz"]
              and ref["pairs_sha256"] == manifest[f"d1/primary/{key}/pairs.json"]
              and ref["build_sha256"] == manifest["build/build.json"]
              and ref["plan_sha256"] == manifest["d1/plan.json"], "D1 source disagreement")
        check(cell["observed_p99_ns"] == row["d1"]["p99_ns"]
              and cell["candidate_samples"] == row["d1"]["count"] == 150_000
              and cell["rank"] == 148_500 and row["d1"]["admitted"] is False
              and get["successful"] == 10_000 and get["rank"] == 9_900
              and all(row[name] is None for name in ("budget_ns", "margin_ns", "verdict")),
              "rank, count or admission disagreement")
        ladder = native["ladders"][size]
        reasons = set(row["withheld"]) | set(cell["withheld"])
        if not native["r9"]["complete"]:
            reasons.add("stopped_group")
        cells[key] = dict(
            get_p99_ns=get["p99_ns"], get_rank=get["rank"], get_samples=get["successful"],
            get_phase_sha256=manifest[f"process/i5-native/{key}/phase.json"],
            get_plan_sha256=manifest[f"process/i5-native/{key}/plan.json"],
            saturation_ops_per_sec=ladder["ops_per_sec"], ladder_end_ns=ladder["absolute_end_ns"],
            d1_reference=ref, d1_p99_ns=cell["observed_p99_ns"], d1_rank=cell["rank"],
            d1_receipt_sha256=ref["compact_sha256"], d1_pairs_sha256=ref["pairs_sha256"],
            d1_completed_sha256=ref["completed_sha256"], fsync_p99_ns=row["fsync_p99_ns"],
            idle_p99_ns=row["idle_p99_ns"], loaded_p99_ns=row["loaded_p99_ns"],
            withheld=sorted(reasons), local_p99_ns=None, budget_ns=None, margin_ns=None, verdict=None)
    return dict(schema_version=2, scope="archived_local_diagnostic", release_eligible=False,
                attempt=group["attempt"], manifest_sha256=group["manifest_sha256"],
                registration_sha256=registration, r9_complete=native["r9"]["complete"],
                binary_sha256=native["resources"]["binary_sha256"],
                grid_sha256=manifest["process/grid.json"], journal_sha256=manifest["fsync/fsync.json"],
                interruption=native["r9"]["interruption"], cells=cells)


def inspect_group(section, group):
    attempt = group["attempt"]
    check(all(re.fullmatch(r"[0-9]{2}", group[k]) for k in ("attempt", "fsync", "other_fsync"))
          and group["fsync"] != group["other_fsync"] and group["sizes"] in ([128, 4096], [4096]),
          "invalid group selection")
    base = section / "d1"
    roots = dict(process=section / "unpacked" / attempt, d1=base / "local-d1-01",
                 build=base / "build", fsync=base / ("fsync-" + group["fsync"]),
                 other_fsync=base / ("fsync-" + group["other_fsync"]))
    path = section / f"manifest-{attempt}.json"
    manifest = checked_json(path, group["manifest_sha256"])
    snapshot(roots, manifest)
    campaign = inspect_campaign(roots["d1"], group["completed_sha256"])
    native = join(roots, tuple(group["sizes"]))
    machine, boot = [line.split()[0] for line in (roots["process"] / "machine.txt").read_text().splitlines()]
    result = bind_group(group, campaign, native, manifest, machine, boot)
    snapshot(roots, manifest)
    checked_json(path, group["manifest_sha256"])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("section", type=Path)
    parser.add_argument("passport", type=Path)
    parser.add_argument("--passport-sha256", required=True)
    parser.add_argument("--attempt", required=True)
    args = parser.parse_args()
    passport = checked_json(args.passport, args.passport_sha256)
    groups = passport["groups"]
    check(passport["schema_version"] == 1 and passport["scope"] == "archived_local_diagnostic"
          and len({g["registration_sha256"] for g in groups}) == len(groups)
          and len({g["attempt"] for g in groups}) == len(groups), "ambiguous group")
    group, = (g for g in groups if g["attempt"] == args.attempt)
    result = inspect_group(args.section, group)
    print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
