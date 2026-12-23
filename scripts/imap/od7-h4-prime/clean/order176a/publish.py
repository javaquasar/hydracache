"""Make the portable §176a tables from the isolated executions and their controls."""
import csv
import json
from pathlib import Path
import argparse

from comparison import MAP, need, write_csv
from execution import read
from install import digest


def rows(folder, name):
    with (folder / (name + ".csv")).open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def local_run(root, attempt):
    folder = root / "rust03" / attempt
    expected = read(root / "local-controls.json")["cases"][attempt]
    for line in (folder / "SHA256SUMS").read_text().splitlines():
        p = (folder / line[66:]).resolve()
        need(p.is_relative_to(folder.resolve()) and digest(p) == line[:64], "local receipt")
    ev = folder / "evidence"
    summary = read(ev / "loopback.json")
    need(summary["complete"] is True and not summary["measurement_comparison"], "functional only")
    need([summary["profile"], summary["rate_mode"]] == expected, "controls")
    need(summary["s2_startup_identity_stable"] and summary["placement_stable"], "topology drift")
    need(summary["request_keys_audited"] and not summary["timer_cpu_pinned"], "local identity")
    need(summary["quickack_variant"] == "E" and summary["preloaded"] == 271, "policy or preload")
    snapshots = sorted(ev.glob("owners-*.json"))
    need(len(snapshots) == 5, "map checks")
    for p in snapshots:
        witness = read(p)["Ok"]
        need(witness["map_sha256"] == MAP and witness["leader_two_term_one"]
             and len(witness["observation"]["owners"]) == 271, "map")
    totals = {}
    for family in ("value", "window_update"):
        for field in ("attempts", "successes", "failures", "skipped", "unbound"):
            changes = [r["after"][family][field] - r["before"][family][field] for r in summary["quickack"]]
            need(len(changes) == 3 and min(changes) >= 0, "QUICKACK reset")
            totals[family + "_" + field] = sum(changes)
            if field in ("failures", "unbound"):
                need(not any(changes), "QUICKACK failed")
            if family == "value" and field in ("attempts", "successes"):
                need(changes == [4472, 4421, 4419], "QUICKACK owner counts")
    return dict(run=attempt, variant=expected[0], rate_profile=expected[1], maps=len(snapshots),
                preload=summary["preloaded"], **totals)


def excerpt(root):
    # A window around each unintended fifth SDK start, not an ordered-arrival claim.
    ev = root / "rust03/loopback03/evidence"
    attempts = read(ev / "loopback-cap4-measurement.json")["phase"]["attempts"]
    by_id = sorted(attempts, key=lambda a: a["id"])
    by_start = sorted(attempts, key=lambda a: (a["primary"]["start_ns"], a["id"]))
    last, run, chosen = None, 0, set()
    for rank, row in enumerate(by_start):
        slot = row["owner_slot"]
        run = run + 1 if slot == last else 1
        if slot != 2 and run >= 5:
            chosen.update(range(max(rank - 14, 0), min(rank + 4, len(by_start))))
        last = slot
    for rank in sorted(chosen):
        slot, issued = by_start[rank], by_id[rank]
        yield dict(rank=rank, scheduled_id=issued["id"], scheduled_owner=issued["owner_slot"],
                   actual_id=slot["id"], actual_owner=slot["owner_slot"], scheduled_ns=slot["scheduled_ns"],
                   sdk_start_ns=slot["primary"]["start_ns"], pre_ns=slot["primary"]["start_ns"] - slot["scheduled_ns"])


def publish(root, design, out, receipts):
    out.mkdir()
    for name in ("cohorts.csv", "matrix.csv", "design.json"):
        with (out / name).open("xb") as f:
            f.write((design / name).read_bytes())
    for name in ("phases", "queue", "reordered"):
        all_rows = []
        for i in range(1, 6):
            folder = root / f"analysis-loopback0{i}-02"
            if name == "reordered" and not (folder / "reordered.csv").exists():
                continue
            all_rows.extend(rows(folder, name))
        write_csv(out / (name + ".csv"), all_rows)
    checks = [local_run(receipts, f"loopback0{i}") for i in range(2, 6)]
    write_csv(out / "receipts.csv", checks)
    write_csv(out / "sdk-window.csv", list(excerpt(receipts)))
    print("verified GET", sum(s["value_successes"] for s in checks), "maps", sum(s["maps"] for s in checks))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for key in ("section", "design", "output"):
        cli.add_argument(key, type=Path)
    cli.add_argument("--receipts", type=Path, help="override source of original run receipts for offline replay")
    args = cli.parse_args()
    publish(args.section, args.design, args.output, args.receipts or args.section)
