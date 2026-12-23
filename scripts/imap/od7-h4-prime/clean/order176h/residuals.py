"""Threshold transitions for paired IDs and held-block residual counts, without changing any ranks."""
import argparse
import hashlib
import json
from pathlib import Path
import pandas as pd


def paired(matched, dest):
    meta = json.loads((matched / "summary.json").read_bytes())
    raw = matched / "matched.csv.gz"
    with raw.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != meta["files"][raw.name]:
            raise ValueError("wrong match file")
    cols = ["traversal", "arm", "block", "original_id", "use_index", "owner", "cohort", "slot_change"]
    variants = ("original", "cap4")
    cols += [v+"_"+x for v in variants for x in ("sdk_ns", "same", "period_inside")]
    frame = pd.read_csv(raw, usecols=cols)
    if len(frame) != 196608 or frame.duplicated(cols[:5]).any():
        raise ValueError("incomplete or duplicate paired IDs")
    for v in variants:
        frame[v] = frame[v + "_sdk_ns"] >= 1200000
        if not (frame[v + "_period_inside"].eq(-1) == frame.block.lt(2)).all():
            raise ValueError("training blocks mixed with held data")
    movements, residuals = [], []
    for (t, a), group in frame.groupby(["traversal", "arm"], sort=True):
        if len(group) != 49152:
            raise ValueError("arm denominator")
        for slot, role in enumerate(("all", "F0", "F1", "L2"), -1):
            sample = group if slot < 0 else group[group.owner == slot]
            groups = {"all": sample, **{key: x for key, x in sample.groupby("cohort", sort=True)}}
            targets = sample[sample.cohort == "old_follower_5_plus"]
            groups["old_5_unchanged_ordinal"] = targets[targets.slot_change == 0]
            groups["old_5_moved"] = targets[targets.slot_change != 0]
            for label, rows in groups.items():
                if not len(rows):
                    continue
                before, after = rows.original, rows.cap4
                movements.append(dict(traversal=t, arm=a, role=role, cohort=label, n=len(rows),
                                      both_slow=(before & after).sum(), only_original=(before & ~after).sum(),
                                      only_cap4=(~before & after).sum(), neither=(~before & ~after).sum(),
                                      delta=after.sum()-before.sum()))
            held = sample[sample.block >= 2]
            for variant in variants:
                for same in ("all", "active", "no_same"):
                    rows = held if same == "all" else held[held[variant + "_same"].gt(0) == (same == "active")]
                    slow = rows[variant]
                    inside = rows[variant + "_period_inside"].eq(1)
                    residuals.append(dict(traversal=t, arm=a, role=role, variant=variant, state=same, n=len(rows),
                                          slow=slow.sum(), inside=inside.sum(), inside_slow=(slow & inside).sum(),
                                          outside=(~inside).sum(), outside_slow=(slow & ~inside).sum()))
    for records, name in [(movements, "threshold-transitions.csv"), (residuals, "residuals.csv")]:
        pd.DataFrame(records).to_csv(dest / name, index=False, mode="x", lineterminator="\n")
        print(name, len(records))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("matched", type=Path)
    cli.add_argument("dest", type=Path)
    paired(**vars(cli.parse_args()))
