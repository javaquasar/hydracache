"""Additional sensitivity check for uninterrupted demand, using the independent reader."""
import argparse
from itertools import groupby
import json
from pathlib import Path

HALF = 500_000_000


def runs(records, top, exclude_idle):
    found = []
    for label, blocks in records.items():
        for number, block in blocks.items():
            phase = block["phases"]["measurement"]
            windows = [w for w in phase["windows"]
                       if w["kind"] == "regular" and w["b_ns"] - w["a_ns"] == HALF]
            for i, win in enumerate(windows):
                if win["a_ns"] != HALF * i:
                    raise ValueError("non-consecutive half seconds")
            for slot in ("0", "1", "2"):
                def deficit(window):
                    data = window["slots"][slot]
                    if exclude_idle and data["idle_ns"]:
                        return False
                    remaining = data["busy_ns"] - data[top]
                    return (2 * remaining >= HALF and data["starts"] > data["replies"]
                            and data["starts"] * remaining > data["replies"] * HALF)

                for keep, group in groupby(windows, deficit):
                    parts = list(group)
                    if keep and len(parts) >= 2:
                        found.append(dict(label=label, block=number, slot=slot,
                                          complete=phase["outcomes"]["refusals"] == 0,
                                          start_ns=parts[0]["a_ns"], windows=len(parts),
                                          idle_ns=sum(w["slots"][slot]["idle_ns"] for w in parts)))
    return found


def describe(items):
    return dict(runs=len(items), by_slot=[sum(r["slot"] == s for r in items) for s in ("0", "1", "2")],
                blocks=len({(r["label"], r["block"]) for r in items}),
                stops=len({(r["label"], r["block"]) for r in items if not r["complete"]}))


def check(raw):
    base = runs(raw, "top1_ns", False)
    first = runs(raw, "top1_ns", True)
    five = runs(raw, "top5_ns", True)
    return dict(original=describe(base),
                original_runs_without_any_idle=describe([r for r in base if not r["idle_ns"]]),
                robust1=dict(**describe(first), intervals=first),
                robust5=dict(**describe(five), intervals=five))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw", type=Path)
    source = json.loads(parser.parse_args().raw.read_bytes())
    print(json.dumps(check(source["blocks"]), sort_keys=True))
