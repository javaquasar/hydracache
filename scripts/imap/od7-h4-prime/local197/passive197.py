"""Passive self-observation only. No cluster, polling or artificial contention."""
import hashlib
import json
import os
from pathlib import Path
import platform
import sys
import time

from snapshot197 import snapshot


def observe():
    files = [Path(__file__), Path(__file__).with_name("snapshot197.py")]
    before = snapshot({"self":os.getpid()})
    time.sleep(1)
    after = snapshot({"self":os.getpid()})
    return dict(schema_version=1,scope="self only, one voluntary sleep",release_eligible=False,
                kernel=platform.release(),python=platform.python_version(),
                monotonic_resolution_seconds=time.clock_getres(time.CLOCK_MONOTONIC),
                files={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
                before=before,after=after)


if __name__ == "__main__":
    with Path(sys.argv[1]).open("x", encoding="utf-8") as f:
        json.dump(observe(),f,indent=2)
        f.write("\n")
