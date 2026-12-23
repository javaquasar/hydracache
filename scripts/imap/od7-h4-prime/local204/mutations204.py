"""Negative replay controls on disposable copies only. Never starts the worker."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from control204 import BASE, HERE, require, sha


def run_tests(temp):
    src = HERE.relative_to(Path.cwd())
    dst = temp/BASE
    shutil.copytree(src, temp/src)
    for folder in ("build-01", "attempt-01"):
        shutil.copytree(BASE/folder, dst/folder)
    for name in ("sealed.json", "design.json"):
        shutil.copyfile(BASE/name, dst/name)

    def replay():
        return subprocess.run([sys.executable, "-B", str(src/"control204.py"), "replay"],
                              cwd=temp, capture_output=True, text=True)

    def line(obj):
        return (json.dumps(obj)+"\n").encode()

    require(replay().returncode == 0, "unmodified replay failed")
    out = dst/"attempt-01"
    path = out/"raw.jsonl"
    raw = path.read_bytes()
    lines = raw.splitlines(keepends=True)
    ref = json.loads(lines[13])
    result = out/"result.json"
    original = result.read_bytes()
    trials = {"missing last": b"".join(lines[:-1]), "truncated": raw[:-1],
              "extra": raw+lines[-1], "reordered": lines[1]+lines[0]+b"".join(lines[2:])}
    for key, value in (("tid", 0), ("boot_id", "wrong"), ("cpu_mask", [3]), ("result", 0),
                       ("work_finish_ns", ref["work_start_ns"]), ("group", {}), ("iterations", 0),
                       ("thread_resolution_ns", 99), ("before", dict(ref["before"], sched_run_ns=0))):
        trials[key] = b"".join(lines[:13])+line(dict(ref, **{key: value}))+b"".join(lines[14:])
    failures = {}

    def reject(name):
        p = replay()
        require(p.returncode != 0 and "ValueError:" in p.stderr, name)
        failures[name] = p.stderr.splitlines()[-1]

    for name, value in trials.items():
        path.write_bytes(value)
        result.write_bytes(line(dict(json.loads(original), raw_sha256=sha(path))))
        reject(name)
    path.write_bytes(raw)
    result.write_bytes(original)
    for file in (temp/src/"collector204.c", dst/"build-01/collector204", dst/"design.json",
                 dst/"sealed.json", out/"requests.txt", out/"environment.json", out/"case.json"):
        saved = file.read_bytes()
        file.write_bytes(saved+b" ")
        reject(file.name)
        file.write_bytes(saved)
    require(replay().returncode == 0, "restored replay failed")
    return failures


if __name__ == "__main__":
    with TemporaryDirectory(dir=BASE) as folder:
        print(json.dumps(run_tests(Path(folder).resolve()), indent=2, sort_keys=True))