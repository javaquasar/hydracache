"""Use the boundary protocol with artificial counters and no server processes."""
from pathlib import Path
import sys
import time

from observer198 import Observer, serve
from model197 import sample

WINDOW = 32_020_000_000


def clocks(index, side):
    windows = index - 1 if side == "before" else index if side == "after" else 0
    return time.monotonic_ns() + windows * WINDOW


def synthetic_sample(binding, side):
    index = binding["index"]
    started = clocks(index, side)
    template = dict(binding=binding, bridge_ns=10_000_000, drain_ns=10_000_000)
    raw = sample(template, "after" if side == "after" else "before")["snapshot"]
    finished = clocks(index, side)
    initial_start, initial_end = raw["started_ns"], raw["finished_ns"]

    def fit(row):
        for key in ("started_ns", "finished_ns"):
            offset = row[key] - initial_start
            row[key] = started + offset * (finished - started) // (initial_end - initial_start)

    fit(raw)
    for process in raw["processes"].values():
        fit(process)
        for task in process["tasks"]:
            fit(task)
    return raw


if __name__ == "__main__":
    observer = Observer(Path.cwd(), kind="synthetic", sampler=synthetic_sample,
                        clock=lambda index: clocks(index, "after"))
    sys.exit(serve(sys.stdin.buffer, sys.stdout.buffer, observer))
