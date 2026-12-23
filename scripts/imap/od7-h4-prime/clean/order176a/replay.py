"""Replay §176a evidence, including the early stop. No service is started."""
from pathlib import Path
import argparse
import subprocess
import sys
import json

from install import digest

TOOLS = Path(__file__).resolve().parent
SECTION = Path("target/od7-pipeline-075/section-176a")
TEST = SECTION / "tester"
EXPORT = SECTION / "rust03/export"
DOC = Path("docs/testing/imap/0.75")
KIT = DOC / "od7-local-176a"


def run(*args):
    subprocess.run([sys.executable, "-B", "-X", "utf8", *map(str, args)], check=True)


def replay(out):
    out.mkdir()
    checks = {}

    def compare(result, reference):
        actual = digest(result)
        if actual != digest(reference):
            raise ValueError(f"Different output: {result}")
        checks[result.relative_to(out).as_posix()] = actual

    for test in ("test_install", "test_comparison"):
        run(TOOLS / (test + ".py"))
    oracle = out / "oracle"
    run(TEST / "oracle.py", oracle)
    for name in ("summary.json", "expected.json"):
        compare(oracle / name, TEST / "oracle-02" / name)

    def verify(tool, filename, *args):
        result = out / (filename + ".json")
        run(TEST / (tool + ".py"), *args, result)
        compare(result, TEST / result.name)

    verify("compare_export", "export-rust03-comparison", oracle, EXPORT)
    verify("check_calibration", "cal-rust03", oracle, EXPORT / "calibration.json")
    verify("check_aa", "aa-rust03", EXPORT / "aa-contracts.json")
    verify("check_stopped", "loopback-rust02-stopped", oracle, SECTION / "rust02/loopback01/evidence")
    run(TEST / "test_loopback_controls.py", oracle,
        SECTION / "rust03/loopback03/evidence/loopback-cap4-measurement.json")
    controls = json.loads((SECTION / "local-controls.json").read_bytes())
    for i in range(1, 6):
        label = f"loopback0{i}"
        source = SECTION / ("rust02" if i == 1 else "rust03")
        ev = source / label / "evidence"
        if i > 1:
            verify("check_loopback", "check-" + label, oracle, ev)
        rate = "full" if i == 1 else controls["cases"][label][1]
        run(TOOLS / "execution.py", source / "export", ev, out / f"analysis-{label}-02", label, rate)
    run(TOOLS / "comparison.py", EXPORT, DOC / "od7-local-176/tables/order.csv",
        KIT / "PROTOCOL.md", out / "design")
    run(TOOLS / "publish.py", out, out / "design", out / "tables", "--receipts", SECTION)
    run(TOOLS / "overview.py", out / "tables")
    for item in (out / "tables").iterdir():
        compare(item, KIT / "tables" / item.name)
    if len(checks) != 19:
        raise ValueError("Incomplete verification set")
    with (out / "replay.json").open("x", encoding="utf-8", newline="") as f:
        json.dump(checks, f, sort_keys=True, indent=2)
        f.write("\n")
    print("Identical outputs", len(checks))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("out", type=Path, help="new directory for the offline reconstruction")
    replay(cli.parse_args().out)
