"""Reproduce the §163 reference on sealed T12 data before decomposing it."""
import argparse
from hashlib import file_digest
import json
from pathlib import Path
import sys

LOCAL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LOCAL / "control"))
from blocks import require
import service

KIT = Path("docs/testing/imap/0.75")
RUNS = Path("target/od7-pipeline-075/section-162/runs")
PINS = {162: "2f40c33a5c10597d6775a69a3c59103c3f3d9b17708953bc2f387ba1877641f0",
        163: "c9e3da0790b2bd7a1296c5a60c775b2f39cb2c80666ffb49549eebf8ac43d120",
        167: "ea6f3b094eb09ae8a22d891206b52866223db045833e250bac95862a37c8d356"}


def sha(path):
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def emit(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(value, f, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
        f.write("\n")


def pins(number):
    path = KIT / f"od7-local-{number}/checks.json"
    require(sha(path) == PINS[number], "historical checks changed")
    return read(path)


def original():
    checks = pins(163)
    for name in ("service.py", "blocks.py"):
        require(sha(LOCAL/"control"/name) == checks["reader_hashes"][name], "reader changed")
    base = KIT/"od7-local-163"
    for name in ("service.json", "t12.json"):
        require(sha(base/name) == checks["outputs"][name], "reference changed")
    t12 = read(base/"t12.json")
    tag = t12["attempt"]
    require(sha(base/"lanes.json") == checks["outputs"]["lanes.json"], "lane reference")
    lanes = read(base/"lanes.json")["slots"]
    # The historical service script used the release timestamp, 405 ns after ticket reception.
    require(all(v["cutoffs"]["ticket_received"]["cutoff_ns"] == t12["cutoff_ns"]
                and v["cutoffs"]["operation_released"]["cutoff_ns"] == t12["cutoff_ns"] + 405
                for v in lanes), "cutoffs changed")
    run = dict(tag=tag, archive_sha256=t12["archive_sha256"],
               stop=dict(refused_id=t12["first_refused_id"], cutoff_ns=t12["cutoff_ns"] + 405,
                         stages=dict(sdk_pending=sum(s["awaiting_sdk_reply"] for s in t12["slots"]))))
    actual = service.analyze(run, RUNS)
    expected, = [v for v in read(base/"service.json") if v["tag"] == tag]
    require(actual == expected, "T12 historical accounting changed")
    return actual


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    emit(parser.parse_args().output, original())
    print("PASS T12: original blocks, four marked server phases, three matched prefixes and stop")
