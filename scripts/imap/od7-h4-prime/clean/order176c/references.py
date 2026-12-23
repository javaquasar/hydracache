"""Replay the archived registrars only. No cluster, stand controller or live issuance."""
import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import tarfile
import tempfile

ROOT = Path("target/od7-pipeline-075")
S2 = ROOT / "section-175c"
PREVIOUS = ROOT / "section-176b"
DOC = Path("docs/testing/imap/0.75")
MATRIX = DOC / "od7-local-176a/tables/matrix.csv"
SAMPLE = S2 / "s2-175c-be/attempts/comparison-e-linux-1/archive/evidence.tar.gz"
NATIVE = PREVIOUS / "coordinator/registration-01.py"
OLD = "4858fbd02525bd0b6980d76746bbdcda35b83e4b305baaf6afc5d109edcb1ea2"
NEW = "8ea6629f95ea0dc9430551e20d9175972ca50c636fd2b38b6f882e7360439fa8"
HISTORICAL = (
    ("cal", "calibration-e-linux"),
    *(("aa", f"aa-e-linux-{i}") for i in range(1, 5)),
    *(("be", f"comparison-e-linux-{i}") for i in range(1, 3)),
)


def need(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def save(path, obj):
    with path.open("x", encoding="utf-8") as f:
        json.dump(obj, f, sort_keys=True, indent=2)
        f.write("\n")


def inputs():
    need(sha(MATRIX) == "065c39355a369882f8f34203a2773bf9dace4019af8fd68a6a784b89a38d39a9", "matrix")
    need(sha(SAMPLE) == "0b61f9d21ebaf4eee0213053877e0660ab7c79264544ab1a8023a621f09613a4", "evidence")
    need(sha(NATIVE) == "8dd225c6141f8e554e1545b6d07e9924c49418f3123a5ac796b16390fd61b4fc", "registrar")
    return runpy.run_path(str(NATIVE))


def unpack(private, archive, old):
    need(sha(archive) == (OLD if old else NEW), "unrecognized archive")
    with tarfile.open(archive, "r:gz") as raw:
        items = [m for m in raw if m.name != "binary-receipt.json"]
        need(len(items) == 2 and all(m.isfile() for m in items), "binary inventory")
        harness, = [raw.extractfile(m).read() for m in items if Path(m.name).name.startswith("hc2_daemon_process")]
        server, = [raw.extractfile(m).read() for m in items if m.name == "hydracache-server"]
    # env!(CARGO_BIN_EXE_...) is part of the archived test. Only materialize its
    # daemon in the temporary mount private to this process and its children.
    prefix = b"/dev/shm" if old else b"/var/tmp"
    [embedded] = set(re.findall(prefix + rb"/[A-Za-z0-9._/-]{5,200}/release/hydracache-server", harness))
    daemon = Path(embedded.decode("ascii"))
    need(daemon.is_relative_to(prefix.decode()) and ".." not in daemon.parts and not daemon.exists(),
         "unexpected daemon path")
    daemon.parent.mkdir(parents=True)
    test = private / ("previous" if old else "selected")
    for path, data in ((daemon, server), (test, harness)):
        with path.open("xb") as f:
            f.write(data)
        path.chmod(0o500)
    return test, {"harness_sha256": sha(test), "daemon_sha256": sha(daemon)}


def earlier(output, binary, build, operations):
    with MATRIX.open(encoding="utf-8", newline="") as f:
        controls = [r for r in csv.DictReader(f) if r["variant"] == "original"]
    need(len(controls) == len(HISTORICAL), "old coverage")
    records = []
    for (stage, label), position in zip(HISTORICAL, controls, strict=True):
        directory = S2 / f"s2-175c-{stage}"
        saved = directory / "references" / (label + ".json")
        old = read(saved)
        need(old["build"] == build and "order176b" not in old, "wrong historical build")
        folder = output / label
        folder.mkdir()
        cfg = operations["config"](position, folder)
        save(folder / "config.json", cfg)
        target = folder / "reference.json"
        env = dict(PATH="/usr/bin:/bin", LANG="C.UTF-8", HYDRACACHE_RUN_DAEMON_PROCESS_E2E="1",
                   HC_OD7_REPEAT_OBSERVATION="off", HYDRACACHE_OD7_QUICKACK_VARIANT="E",
                   HYDRACACHE_OD7_FIXED_OWNERS="1",
                   HYDRACACHE_OD7_FIXED_OWNERS_PORTS=",".join(map(str, old["roster"]["ports"])),
                   HYDRACACHE_OD7_FIXED_OWNERS_REFERENCE=str(target),
                   HYDRACACHE_OD7_FIXED_OWNERS_AX42_CONFIG=str(folder / "config.json"))
        with (folder / "test.log").open("xb") as f:
            result = subprocess.run(["/usr/bin/taskset", "--cpu-list", "0,5-7", str(binary),
                                     "--ignored", "--exact", "od7_fixed_owners_register",
                                     "--test-threads=1", "--nocapture"],
                                    stdout=f, stderr=subprocess.STDOUT, env=env, timeout=30)
        (folder / "test.exit").open("x").write(str(result.returncode))
        need(result.returncode == 0 and sha(saved) == sha(target), f"old reference {label}")
        records.append(dict(name=label, reference_sha256=sha(target), contracts=len(old["blocks"])))
        print(label, "identical", flush=True)
    return records


def previous(output, binary, build, operations):
    operations["check_registration"](binary, MATRIX, SAMPLE, PREVIOUS / "rust02/export", output)
    summary = read(output / "summary.json")
    saved = PREVIOUS / "registration-01"
    need(summary["build"] == build and summary == read(saved / "summary.json"), "previous build or reference")
    for name in [*summary["receipts"], "legacy"]:
        need(sha(output / name / "reference.json") == sha(saved / name / "reference.json"),
             f"reference changed {name}")
    return summary


def isolated(output):
    import fcntl
    need(Path("/proc/self/uid_map").read_text().split()[::2] == ["0", "1"], "private user namespace")
    for name in ("mnt", "net"):
        with Path("/proc/self/ns", name).open("rb") as ns:
            owner = fcntl.ioctl(ns, 0xb701)
            try:
                need(os.path.samestat(os.fstat(owner), Path("/proc/self/ns/user").stat()), "shared namespace")
            finally:
                os.close(owner)
    need(os.sched_getaffinity(0) == set(range(8)), "unexpected CPU placement")
    operations = inputs()
    output.mkdir()
    with tempfile.TemporaryDirectory(prefix="od7-176c-registrar-", dir="/tmp") as name:
        private = Path(name)
        mounts = []
        try:
            for n, location in enumerate(("/dev/shm", "/var/tmp")):
                hidden = private / f"private-{n}"
                hidden.mkdir()
                subprocess.run(["/usr/bin/mount", "--bind", str(hidden), location], check=True)
                mounts.append(location)
                need(os.path.samefile(hidden, location), "private mount")
            old, old_build = unpack(private, S2 / "binaries-01/binaries.tar.gz", True)
            saved, previous_build = unpack(private, PREVIOUS / "rust02/binaries.tar.gz", False)
            records = earlier(output, old, old_build, operations)
            newer = previous(output / "previous", saved, previous_build, operations)
            save(output / "summary.json", dict(historical=records, historical_build=old_build,
                 historical_contracts=sum(r["contracts"] for r in records), previous_build=previous_build,
                 matching_previous=len(newer["receipts"]), matching_previous_legacy=True,
                 diagnostic_only=True, authorized=False))
        finally:
            for location in reversed(mounts):
                subprocess.run(["/usr/bin/umount", location], check=True)


def candidate(binary, export, output):
    """Use the current build's real registry and admission, with no cluster process."""
    operations = inputs()
    need(sha(export / "manifest.json") == "32c5070a1b678dbc05cbd0157dbee2633cfeeee7aba1c836741bd16e32b45a17",
         "unknown dry export")
    need(sha(binary) == (export.parent / "binaries.sha256").read_text().split()[0], "harness")
    output = output.resolve()
    operations["check_registration"](binary, MATRIX, SAMPLE, export, output)
    summary = read(output / "summary.json")
    prev = PREVIOUS / "registration-01"
    previous_build = read(prev / "summary.json")["build"]
    need(summary["build"]["harness_sha256"] != previous_build["harness_sha256"], "stale harness")
    root = output / "admissions"
    root.mkdir()
    outcomes = []

    def check(folder, name, reference, expected):
        path = root / folder
        path.mkdir()
        evidence = path / "evidence"
        evidence.mkdir()
        env = dict(PATH="/usr/bin:/bin", LANG="C.UTF-8", HYDRACACHE_RUN_DAEMON_PROCESS_E2E="1",
                   HYDRACACHE_OD7_QUICKACK_VARIANT="E", HYDRACACHE_OD7_FIXED_OWNERS="1",
                   HYDRACACHE_OD7_FIXED_OWNERS_PORTS=",".join(map(str, read(reference)["roster"]["ports"])),
                   HYDRACACHE_OD7_FIXED_OWNERS_REFERENCE=str(reference.resolve()),
                   HYDRACACHE_OD7_FIXED_OWNERS_AX42_CONFIG=str(output / name / "config.json"),
                   HC_OD7_ORDER176B_OUTPUT=str(evidence))
        if name != "legacy":
            env["HC_OD7_ORDER176B_POSITION"] = name
        with (path / "test.log").open("xb") as f:
            result = subprocess.run([str(binary.resolve()), "--ignored", "--exact",
                                     "imap_od7::h4_ax42::order176b::tests::od7_order176b_reference_admission",
                                     "--test-threads=1", "--nocapture"],
                                    stdout=f, stderr=subprocess.STDOUT, env=env, timeout=30)
        (path / "test.exit").open("x").write(str(result.returncode))
        accepted = expected is None
        receipt = evidence / ("owners-reference.json" if accepted else "owners-reference-rejected.json")
        need(receipt.is_file() and (result.returncode == 0) is accepted, f"admission {folder}")
        row = read(receipt)
        need(row["sha256"] == sha(reference), "unbound reference receipt")
        if accepted:
            need(row["reference"] == read(reference), "wrong admitted input")
        else:
            need(row["error"] == expected, "unexpected cause")
        outcomes.append(dict(case=folder, position=name, accepted=accepted,
                             reference_sha256=row["sha256"], receipt_sha256=sha(receipt), error=expected))

    for name in [*summary["receipts"], "legacy"]:
        current = output / name / "reference.json"
        original = prev / name / "reference.json"
        need(read(original) | {"build": summary["build"]} == read(current), "configuration drift")
        check(name, name, current, None)
    affected = "aa-2-original"
    reason = "preregistered build or harness CPU affinity differs"
    check("previous-binary", affected, prev / affected / "reference.json", reason)
    changed = read(output / affected / "reference.json")
    changed["build"]["daemon_sha256"] = "0" * 64
    save(output / "bad-daemon.json", changed)
    check("daemon-only", affected, output / "bad-daemon.json", reason)
    changed = read(output / affected / "reference.json")
    changed["cpu"]["harness"] = "0"
    save(output / "bad-cpu.json", changed)
    check("cpu-only", affected, output / "bad-cpu.json", reason)
    save(output / "admissions.json", dict(local_only=True, execution_authorized=False,
         positions=14, legacy=1, stale_or_cpu=3, rows=outcomes))
    print("admissions", len(outcomes), "checked")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("output", type=Path)
    cli.add_argument("--candidate", type=Path, nargs=2, metavar=("HARNESS", "EXPORT"))
    args = cli.parse_args()
    if args.candidate:
        candidate(*args.candidate, args.output)
    else:
        isolated(args.output.resolve())
