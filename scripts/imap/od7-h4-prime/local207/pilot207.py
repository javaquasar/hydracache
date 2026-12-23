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
        path = dest / (name + ".gz")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gzip.compress(json_bytes(value), compresslevel=3, mtime=0))


if __name__ == "__main__":
    generate(Path(sys.argv[1]))
