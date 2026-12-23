"""Read back V3 files offline. This never starts a run, authorizes a stop or scores OD-7."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / name) for name in ("local188", "local189")]

from i5_cells import FRACTIONS, saturation_report
from i5_common import ACTIVE_LIMIT, Evidence, LOADS, MIN_SAMPLES, SEED, need, same_fields
from i5_native import phase_report
from read_grid import read, read_grid
from read_load import _profile

EXPECTED = sha256(SEED.to_bytes(8, "big") + bytes(120)).hexdigest()


class V3Evidence(Evidence):
    def read(self, name, with_hash=False):
        result = super().read(name, with_hash)
        if name.endswith("/phase.json"):
            phase = result[0] if with_hash else result
            prefix = name.removesuffix("phase.json")
            same_fields(super().read(prefix + "preload.json"), {
                "plan_sha256": phase["plan_sha256"], "planned": 271, "attempted": 271,
                "confirmed": list(range(271)), "failure": None, "release_eligible": False,
            }, "V3 preload")
            for row in phase["measurement"]["ledger"]["attempts"]:
                need(row["observed_value_sha256"] == EXPECTED, "unexpected GET value")
        return result


def single_idle(series):
    need(series["complete"] is True and list(series["windows"]) == ["idle"],
         "one complete idle R9 triplet required")
    window = series["windows"]["idle"]
    same_fields(window, {"loaded": False, "direction_counts": [1667] * 6,
                         "n": 10002, "rank": 9902, "run": 3}, "idle R9")
    return window


def replay_cells(evidence, profile, idle_end):
    rate, ladder = saturation_report(evidence, profile, MIN_SAMPLES)
    first = evidence.read("i5-native/128-saturation-1/phase.json")
    need(idle_end < first["measurement"]["clock"]["start_mono_ns"], "R9 overlaps GET")
    previous = ladder["absolute_end_ns"]
    cells = {}
    for label in LOADS:
        paced = label in FRACTIONS
        report = phase_report(evidence, profile, label, MIN_SAMPLES, ACTIVE_LIMIT if paced else 1,
                              rate * FRACTIONS[label] if paced else None)
        need(previous <= report["clock_start_ns"], "overlap or reversed cell order")
        previous = report["clock_start_ns"] + report["drained_elapsed_ns"]
        same_fields(evidence.read(f"i5-native/128-{label}/summary.json"), {
            "sample_count": MIN_SAMPLES, "p99_ns": report["p99_ns"],
            "completed_in_release_window": report["completed_in_release_window"],
            "completed_in_drain": report["completed_in_drain"], "peak_active": report["peak_active"],
            "r8_linux_absolute": paced,
        }, "V3 cell summary")
        cells[label] = report
    expected = {f"128-saturation-{r['workers']}" for r in ladder["rungs"]}
    expected.update(f"128-{label}" for label in LOADS)
    native = evidence.root / "i5-native"
    need({p.name for p in native.iterdir() if p.is_dir()} == expected,
         "unexpected or missing native phase")
    return ladder, cells


def replay(root):
    series = read_grid(root)
    idle = single_idle(series)
    grid = read(root / "grid.json")
    need(grid["registration_sha256"] == series["registration_sha256"], "registration changed")
    evidence = V3Evidence(root)
    ladder, cells = replay_cells(evidence, _profile(grid, 128), idle["last_bounds_ns"][1])
    return dict(scope="offline receipt subset only", release_eligible=False, stop_authorized=False,
                registration_sha256=series["registration_sha256"], idle=idle, ladder=ladder,
                cells=cells, native_files=evidence.files, L=None, R_release=None, budget=None,
                margin=None, verdict=None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path)
    try:
        print(json.dumps(replay(parser.parse_args().export), allow_nan=False, indent=2))
    except (OSError, EOFError, ValueError, KeyError, TypeError, IndexError, ArithmeticError):
        parser.exit(1, "Incomplete or inconsistent receipts. Retain all raw files.\n")
