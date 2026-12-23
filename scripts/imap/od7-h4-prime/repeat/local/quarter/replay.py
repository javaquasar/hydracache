"""Reproduce the §172 measurements using sealed local files. No native programs are run."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
LAB = HERE.parent
KIT = Path("docs/testing/imap/0.75/od7-local-172")
BASE = Path("target/od7-pipeline-075/section-172")


def check(ok, label):
    if not ok:
        raise ValueError(label)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def execute(*args):
    subprocess.run([sys.executable, "-B", "-X", "utf8", *args], check=True)


def main(out):
    check(sys.version_info >= (3, 11), "Python 3.11 or newer required")
    pins = read(KIT / "checks.json")
    check(sha(KIT / "inputs.json") == pins["manifest"], "manifest changed")
    for rel, pin in read(KIT / "inputs.json").items():
        check(sha(Path(rel)) == pin, "changed input " + rel)
    check(read(BASE / "registration.json") == read(KIT / "registration.json"), "registration copies")
    out.mkdir(exist_ok=False)
    for folder, pattern in ((HERE, "test_*.py"), (HERE / "verify", "test_*.py"),
                            (LAB / "observer/verify", "test_*.py"),
                            (LAB / "message_progress/experiment", "test_*.py"),
                            (LAB / "sustain", "test_cpu.py"), (LAB / "sustain/flow", "test_flow.py")):
        execute("-m", "unittest", "discover", "-s", folder, "-p", pattern, "-v")

    common = [HERE / "verify/check_quarter.py", "--runs", BASE / "runs",
              "--registration", BASE / "registration.json"]
    execute(*common, "--registration-only", "--output", out / "schedules.json")
    execute(*common, "--output", out / "controls.json")
    report = read(out / "controls.json")
    gate = read(BASE / "off-off-admission.json")
    check(gate["accepted"] is report["controls_admissible"], "independent gate changed")
    check(not report["off_on_started"] or gate["accepted"], "unapproved arm")
    execute(HERE / "measure.py", "--report", out / "controls.json", "--out", out / "measured")
    execute(HERE / "independent_flow.py", out / "independent")
    execute(HERE / "detail.py", out / "measured", out / "independent", out / "detail")
    execute(HERE / "timeline.py", out / "measured", out / "timeline")
    execute(HERE / "view.py", out / "measured", out / "overview.html")
    files = {f.relative_to(out).as_posix():sha(f) for f in sorted(out.rglob("*")) if f.is_file()}
    expected = pins["outputs"]
    differences = sorted(p for p in set(files) | set(expected) if files.get(p) != expected.get(p))
    with (out / "readback.json").open("x", encoding="utf-8", newline="\n") as f:
        json.dump(dict(files=files,differences=differences), f, sort_keys=True, indent=2)
        f.write("\n")
    check(not differences, "changed outputs " + str(differences))
    print("verified",len(files),"outputs, 0 differences")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("out", type=Path, help="new directory for recomputed data")
    main(cli.parse_args().out)
