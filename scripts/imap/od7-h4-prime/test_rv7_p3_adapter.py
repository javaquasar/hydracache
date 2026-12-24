"""Linux-only V4.3 integration. No service is launched by these controls."""
from contextlib import ExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4
import zipfile

import rv7_p3_adapter as adapter
from rv7_p3_series import Series, registration, _bytes, _sha
from rv7_p3_receipt import verify_position
from rv7_supervisor import Q4, FORCED_END
from read_grid import read, canonical, digest, need

HERE = Path(__file__).resolve().parent
BINS = os.environ.get("OD7_P3_BINARIES")
ARCHIVE = Path(os.environ.get("OD7_P3_READBACK", HERE.parents[2] /
                              "target/od7-pipeline-075/v3-scout-01/results-01-readback")).resolve()
V4 = HERE.parents[2] / "docs/testing/imap/0.75/od7-p3-local-01.json"


def clean_inert(owner):
    """Test-only cleanup of directly owned Python children after recording Q4."""
    if owner is None:
        return
    for member in owner._members:
        if member.process.poll() is None:
            member.process.kill()
        member.process.wait(timeout=5)
        if member.pidfd is not None:
            member.pidfd.close()
    process = owner._measurement
    if process is not None:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


def preserve(directory, dest, results, summary):
    results.mkdir(parents=True)
    (results / "summary.json").write_bytes(_bytes(summary))
    with zipfile.ZipFile(results / "position.zip", "x", compression=zipfile.ZIP_DEFLATED,
                         compresslevel=1) as archive:
        for folder, name in ((directory, "work"), (dest, "export")):
            if folder.exists():
                for path in folder.rglob("*"):
                    relative = path.relative_to(folder)
                    if "private" not in relative.parts and not path.is_symlink() and path.is_file():
                        archive.write(path, name + "/" + relative.as_posix())
        ack = directory / "run/private/acks.jsonl"
        if ack.is_file():
            archive.write(ack, "acks.jsonl")
    for path in directory.glob("inert-*.log"):
        if path.stat().st_size:
            shutil.copyfile(path, results / path.name)


def inject(stack, instance, fault):
    if fault == "cpu":
        original = instance.probe.verify

        def drift(previous, roles, links, **options):
            os.sched_setaffinity(roles["timer"].pid, {0})
            return original(previous, roles, links, **options)
        stack.enter_context(patch.object(instance.probe, "verify", drift))
    if fault == "memory":
        original = instance.probe.capture

        def low(roles, links, *, limits):
            return original(roles, links, limits=replace(limits, max_peak_rss_kib=1))
        stack.enter_context(patch.object(instance.probe, "capture", low))
    if fault == "extra":
        original = instance.probe.verify

        def extra(previous, roles, links, **options):
            with socket.create_connection(('127.0.0.1', adapter.v3.PORTS[6]), timeout=1):
                return original(previous, roles, links, **options)
        stack.enter_context(patch.object(instance.probe, "verify", extra))
    if fault in ("stop", "private/s2/stop"):
        original = adapter.v3.Owner._spawn

        def revoke(command):
            proc = original(command)
            (instance.root / fault).touch()
            return proc
        stack.enter_context(patch.object(adapter.v3.Owner, "_spawn", staticmethod(revoke)))


def execute_case(parent, base, out, fault):
    need(adapter.namespace() != parent and [n for _, n in socket.if_nameindex()] == ["lo"],
         "namespace must be private")
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True, timeout=5)
    os.sched_setaffinity(0, adapter.v3.BACKGROUND)
    record = read(base / "registration.json")
    series = Series(record, (base / "pin").read_text())
    position = series.status()["next_position"]
    directory = base / "work" / f"p{position:02}"
    dest = base / "export" / directory.name
    instance = adapter.IsolatedPosition(record, parent, ARCHIVE, fault="ack" if fault == "ack" else "")
    summary = dict(position=position, fault=fault, simulated=True, release_eligible=False)
    start = time.monotonic_ns()
    try:
        try:
            with ExitStack() as stack:
                inject(stack, instance, fault)
                series.run(position, instance)
        except ValueError as exc:
            if not fault or str(exc) != "V2 refused, retain owner and evidence":
                raise
        owner = instance.owner
        report = owner._report
        summary.update(outcome=report["outcome"], reason=report.get("reason"),
                       elapsed_ns=time.monotonic_ns() - start, snapshots=len(instance.observations),
                       signals=len(report["termination"]), children=[m.process.poll() for m in owner._members],
                       open_pidfds=sum(not m.pidfd.closed for m in owner._members))
        if fault:
            need(report["outcome"] == Q4 and not report["termination"], "failure did not retain Q4")
            expected = 1 if fault.endswith("stop") else 3
            need(summary["children"] == [None] * expected and summary["open_pidfds"] == expected,
                 "inert children not retained")
            need((directory / "run/stop").exists() and (directory / "run/private/s2/stop").exists(),
                 "missing stop markers")
            if fault == "ack":
                need(owner._measurement.wait(timeout=5) == 75, "worker did not refuse delayed ACK")
                acks = (directory / "run/private/acks.jsonl").read_bytes().splitlines()
                need(len(acks) == 1 and json.loads(acks[0])["ok"] is False, "late ACK admitted")
            else:
                reason = {"cpu": "CPU affinity", "extra": "socket", "memory": "peak RSS",
                          "stop": "stop", "private/s2/stop": "stop"}[fault]
                need(reason in report["reason"], "unexpected refusal " + report["reason"])
            need(series.status()["phase"] == "stopped", "series continued after refusal")
        else:
            need(report["outcome"] == FORCED_END and summary["children"] == [-9] * 3 and
                 summary["signals"] == 3 and summary["open_pidfds"] == 0, "missing V2 end")
            before = time.monotonic_ns()
            checked = series.status()
            summary.update(reopen_ns=time.monotonic_ns() - before, prefix=checked["checked"])
            need(checked["next_position"] == position + 1 and checked["simulated"], "wrong prefix")
            try:
                instance.execute(directory, dest, owner.comparison)
            except ValueError as exc:
                need("spent" in str(exc), "wrong reuse refusal")
            else:
                raise AssertionError("adapter reused")
    finally:
        try:
            if instance.owner and instance.owner._report and "outcome" not in summary:
                summary["reason"] = instance.owner._report.get("reason")
            preserve(directory, dest, out, summary)
        finally:
            clean_inert(instance.owner)


class Controls(unittest.TestCase):
    def test_namespace_refusal(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux required")
        with self.assertRaisesRegex(ValueError, "private loopback"):
            adapter.check_isolation(adapter.namespace())

    def test_r9_exact_limits_and_tamper(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "private").mkdir()
            path = root / "private/r9-registration.json"
            record = dict(id="id", not_before_unix_ms=1000, expires_unix_ms=901000)
            path.write_bytes(canonical(record))
            profile = dict(registration_sha256=digest(canonical(record)), run_id="id")
            for now in (1000, 900999):
                self.assertEqual(adapter.check_registration(root, profile, now), 901000)
            for now in (999, 901000):
                with self.assertRaisesRegex(ValueError, "validity"):
                    adapter.check_registration(root, profile, now)
            record["expires_unix_ms"] += 1
            path.write_bytes(canonical(record))
            with self.assertRaisesRegex(ValueError, "changed"):
                adapter.check_registration(root, profile, 2000)
            profile["registration_sha256"] = digest(canonical(record))
            with self.assertRaisesRegex(ValueError, "validity"):
                adapter.check_registration(root, profile, 2000)


@unittest.skipUnless(sys.platform == "linux" and BINS, "requires verified OD7_P3_BINARIES and Linux")
class Integrated(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="v43-")))
        self.work, self.export = self.base / "work", self.base / "export"
        self.work.mkdir()
        self.export.mkdir()
        bins = Path(BINS).resolve(strict=True)
        record = registration(uuid4().hex, self.work, self.export, bins / "daemon", bins / "test",
                              simulated=True)
        reference = read(V4)
        for key, value in record["builds"].items():
            self.assertEqual(value, reference["build"][key], key)
        (self.base / "registration.json").write_bytes(_bytes(record))
        pin = _sha(_bytes(record))
        (self.base / "pin").write_text(pin)
        self.series = Series(record, pin)
        self.series.create()
        self.results = Path(os.environ.get("RV7_INTEGRATION_ARTIFACT", self.base)) / "isolated" / self._testMethodName

    def case(self, fault=""):
        number = self.series.status()["next_position"]
        saved = self.results / f"p{number:02}"
        task = subprocess.run(["unshare", "-Urn", "--", sys.executable, "-B", str(Path(__file__).resolve()),
                               "--inert", str(adapter.namespace()), str(self.base), str(saved), fault],
                              capture_output=True, timeout=100)
        if task.returncode:
            saved.mkdir(parents=True, exist_ok=True)
            (saved / "failure.log").write_bytes(task.stderr)
            row = read(saved / "summary.json") if (saved / "summary.json").is_file() else {}
            self.fail(f"{fault} {row.get('reason')}: {task.stderr.decode()[-900:]}")
        for path in [*self.work.glob("*.json"), *self.export.glob("*.sha256")]:
            if not (self.results / path.name).exists():
                shutil.copyfile(path, self.results / path.name)
        return read(saved / "summary.json")

    def test_order_and_late_ack(self):
        for i in range(1, 4):
            row = self.case()
            self.assertEqual((row["prefix"], row["snapshots"]), (i, 9))
        self.case("ack")
        self.assertIsNone(self.series.status()["next_position"])
        self.assertEqual(self.series.status()["checked"], 3)
        directory, dest = self.work / "p03", self.export / "p03"
        profile = read(directory / "owner-comparison.json")
        path = directory / "isolation.json"
        raw = path.read_bytes()
        for change in ("ack", "cpu", "listeners", "memory", "pid"):
            data = json.loads(raw)
            sample = data["observations"][1]["sample"]
            if change == "ack":
                data["acks"][1]["ack_ns"] = data["acks"][1]["sent_ns"] + adapter.DEADLINE
            elif change == "cpu":
                sample["processes"]["timer"]["cpus"] = [5]
            elif change == "memory":
                sample["mem_available_kib"] = 1
            elif change == "pid":
                sample["processes"]["timer"]["pid"] += 1
            else:
                first, second = sample["listeners"][:2]
                first["inode"], second["inode"] = second["inode"], first["inode"]
            path.write_bytes(_bytes(data))
            with self.subTest(change=change), self.assertRaises(ValueError):
                verify_position(directory, dest, profile)
        path.write_bytes(raw)
        self.assertTrue(verify_position(directory, dest, profile)["simulated"])

    def test_cpu_drift(self):
        self.case("cpu")

    def test_foreign_socket(self):
        self.case("extra")

    def test_memory_limit(self):
        self.case("memory")

    def test_revoked_after_first_spawn(self):
        self.case("stop")

    def test_s2_revoked_after_first_spawn(self):
        self.case("private/s2/stop")


if __name__ == "__main__":
    if len(sys.argv) == 6 and sys.argv[1] == "--inert":
        execute_case(int(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4]), sys.argv[5])
    else:
        unittest.main()
