"""Recreate §188 synthetic inputs only. No clients, probes or processes."""
import gzip
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local188"))
from i5_examples import items
from i5_common import json_bytes


def generate(dest):
    dest.mkdir(parents=True, exist_ok=False)
    for name, value in items():
        # Reserve distinct preflight, warmup and measurement IDs per window.
        if name.startswith("r9/"):
            # items() builds each paired background after yielding the window.
            if name.startswith("r9/read-"):
                for field in ("window_start_ns", "window_end_ns", "probe_first_ns", "probe_last_ns"):
                    value[field] += 3000000000000
            value["run"] *= 3
            p = value["p99_ns"]
            value["by_direction_ns"] = [p - 3, p, p, p, p + 1, p + 2]
            value["directions"] = [
                dict(src=a, dst=b, buckets=[[185000, 1650], [q, 1], [q + 10, 16]])
                for (a, b), q in zip(((0, 1), (0, 2), (1, 0), (1, 2), (2, 0), (2, 1)),
                                     value["by_direction_ns"])]
            value.update(transport="authenticated_member_rpc", request_bytes=64, reply_bytes=64,
                         period_per_direction_ns=15000000, deadline_ns=100000000,
                         failed=0, late=0, valid_through_end=True)
        path = dest / (name + ".gz")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gzip.compress(json_bytes(value), compresslevel=3, mtime=0))


if __name__ == "__main__":
    generate(Path(sys.argv[1]))
