"""V2 integration against a historical projection and inert child processes."""

import dataclasses
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[3]
ARTIFACT = Path(os.environ.get(
    "RV7_INTEGRATION_ARTIFACT", ROOT / "target/od7-pipeline-075/v2/integration",
))
HISTORY = ROOT / "target/od7-pipeline-075/section-189/unpacked/04"
import rv7_supervisor
import rv7_preflight
from test_rv7_v2_export import observation, project


FORCED = "forced end of a disposable group"
Q4 = "q4_departure_unproved"
MEMBER = [sys.executable, "-c", "import time; time.sleep(120)"]
SUCCESS = [sys.executable, "-c", "pass"]
CRASH = [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"]
ERROR = [sys.executable, "-c", "raise SystemExit(73)"]


def read(path):
    return json.loads(path.read_bytes())


def edit(path, mutate):
    contents = read(path)
    mutate(contents)
    path.write_text(json.dumps(contents, separators=(",", ":")), encoding="utf-8")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inventory(root):
    return {
        p.relative_to(root).as_posix(): [p.stat().st_size, digest(p)]
        for p in sorted(root.rglob("*")) if p.is_file()
    }


def independent_primary_recount(root, replay, check):
    r9 = [
        row
        for slot in range(3)
        for row in read(root / f"results/2-{slot}.json")["series"]["samples"]
    ]
    check.assertEqual({row["id"] for row in r9}, set(range(10002)))
    check.assertEqual(len(r9), 10002)
    idle_p99 = sorted(row["received_ns"] - row["sent_ns"] for row in r9)[9901]
    check.assertEqual(replay["idle"]["p99_ns"], idle_p99)
    checked = {}
    expected_hash = hashlib.sha256((75007).to_bytes(8, "big") + bytes(120)).hexdigest()
    for path in sorted((root / "i5-native").glob("128-*/phase.json")):
        measurement = read(path)["measurement"]
        rows = measurement["ledger"]["attempts"]
        operations = measurement["dispatch"]
        for issued in (rows, operations["releases"], operations["reaps"]):
            check.assertEqual(len(issued), 10000)
            check.assertEqual({row["id"] for row in issued}, set(range(10000)))
        check.assertTrue(all(row["observed_value_sha256"] == expected_hash for row in rows))
        check.assertEqual(read(path.with_name("preload.json"))["confirmed"], list(range(271)))
        p99 = sorted(row["primary"]["reply_ns"] - row["scheduled_ns"] for row in rows)[9899]
        label = path.parent.name.removeprefix("128-")
        window_end = operations["window_end_ns"]
        drained = sum(row["done_ns"] >= window_end for row in rows)
        if label in replay["cells"]:
            check.assertEqual(replay["cells"][label]["p99_ns"], p99)
            check.assertEqual(replay["cells"][label]["completed_in_drain"], drained)
        checked[label] = {"unique_gets": len(rows), "p99_ns": p99, "completed_in_drain": drained}
    check.assertEqual(len(checked), 8)
    return {"idle_r9": {"unique_probes": len(r9), "p99_ns": idle_p99}, "phases": checked}


@unittest.skipUnless((HISTORY / "grid.json").is_file(), "historical §189 attempt 04 unavailable")
@unittest.skipUnless(hasattr(signal, "pidfd_send_signal"), "Linux pidfd signals required")
class Integration(unittest.TestCase):
    def run_case(self, *, change=None, measure=SUCCESS, complete=True, success=False, reason=None):
        ARTIFACT.mkdir(parents=True, exist_ok=True)
        run = Path(tempfile.mkdtemp(prefix=self._testMethodName + "-", dir=ARTIFACT))
        data = read(HISTORY / "grid.json")
        journal = run / "owner.jsonl"
        owner = rv7_supervisor.Supervisor(
            run_id=data["registration_id"],
            registration_sha256=data["registration_sha256"],
            disposable_synthetic=True,
            journal=journal,
        )
        workers = []
        real_spawn = subprocess.Popen

        def capture_spawn(*args, **kwargs):
            process = real_spawn(*args, **kwargs)
            workers.append(process)
            return process

        scratch = tempfile.TemporaryDirectory(prefix="rv7-v2-copies-")
        source, exported = Path(scratch.name) / "source", Path(scratch.name) / "exported"
        try:
            with patch.object(subprocess, "Popen", side_effect=capture_spawn):
                self.assertTrue(owner.start_members([MEMBER] * 3))
                members = tuple(workers)
                self.assertEqual(len(members), 3)
                self.assertEqual(tuple(owner.member_pids), tuple(p.pid for p in members))
                project(source, pids=tuple(owner.member_pids))
                shutil.copytree(source, exported)
                witness = observation(source)
                if change is not None:
                    replacement = change(source, exported, witness)
                    if replacement is not None:
                        witness = replacement
                with patch.object(signal, "pidfd_send_signal", wraps=signal.pidfd_send_signal) as sender:
                    self.assertIs(owner.run_measurement(measure), complete)
                    self.assertEqual(sender.call_count, 0)
                    final = owner.finish(source, exported, witness)
                    signals = sender.call_count
                    self.assertEqual(owner.finish(source, exported, witness), final)
                    self.assertEqual(sender.call_count, signals)
                result = {
                    "test": self._testMethodName,
                    "historical_projection": True,
                    "synthetic_fields": ["pid", "dashboard indices", "owner observations"],
                    "stand_in_children": True,
                    "measurement_exit": workers[-1].returncode,
                    "processes_before_cleanup": [p.poll() for p in members],
                    "signals": [list(call.args) for call in sender.call_args_list],
                    "outcome": final,
                }
                records = [json.loads(line) for line in journal.read_text().splitlines()]
                events = [record["event"] for record in records]
                result["owner_events"] = events
                (run / "case.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
                if success:
                    result["source_inventory"] = inventory(source)
                    result["exported_inventory"] = inventory(exported)
                    result["primary_recount"] = independent_primary_recount(
                        exported, rv7_preflight.replay(exported), self,
                    )
                (run / "case.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
                if success:
                    self.assertEqual(final["outcome"], FORCED)
                    self.assertEqual(signals, 3)
                    self.assertTrue(all(call.args[1] == signal.SIGKILL for call in sender.call_args_list))
                    self.assertEqual(events[-5:], [
                        "termination_authorized", "member_termination", "member_termination",
                        "member_termination", "forced_end",
                    ])
                    receipt = records[events.index("termination_authorized")]["receipt"]
                    self.assertEqual(receipt["issued"], 80_000)
                    self.assertEqual(receipt["terminal"], 80_000)
                    self.assertEqual(receipt["active"], 0)
                    self.assertEqual(receipt["files"], len(result["source_inventory"]))
                    self.assertEqual(result["source_inventory"], result["exported_inventory"])
                    self.assertEqual({name: [size, digest] for name, size, digest in receipt["manifest"]},
                                     result["source_inventory"])
                    raw = json.dumps(receipt["manifest"], separators=(",", ":")).encode()
                    self.assertEqual(hashlib.sha256(raw).hexdigest(), receipt["manifest_sha256"])
                    self.assertTrue(all(p.poll() == -signal.SIGKILL for p in members))
                else:
                    self.assertEqual(final["outcome"], Q4)
                    self.assertEqual(signals, 0)
                    self.assertEqual(events[-1], "q4")
                    self.assertNotIn("termination_authorized", events)
                    self.assertTrue(all(p.poll() is None for p in members))
                    if reason is not None:
                        self.assertIn(reason, final["reason"])
        finally:
            for worker in workers:
                if worker.poll() is None:
                    worker.kill()
                worker.wait(timeout=10)
            for member in owner._members:
                if member.pidfd is not None:
                    member.pidfd.close()
            scratch.cleanup()

    def test_complete_export(self):
        self.run_case(success=True)

    def test_foreign_issue(self):
        self.run_case(change=lambda source, exported, witness: dataclasses.replace(
            witness, foreign_issues=1), reason="foreign")

    def test_pending_drain(self):
        self.run_case(change=lambda source, exported, witness: dataclasses.replace(
            witness, active=1), reason="outstanding")

    def test_mirrored_status(self):
        def duplicate(source, exported, witness):
            for root in (source, exported):
                edit(root / "native-before.json", lambda d: d.update(status=[d["status"][0]] * 3))
            return observation(source)
        self.run_case(change=duplicate, reason="duplicated")

    def test_shared_file(self):
        def alias(source, exported, witness):
            path = exported / "build.txt"
            path.unlink()
            path.hardlink_to(source / "build.txt")
        self.run_case(change=alias, reason="independent file")

    def test_export_lost_phase(self):
        self.run_case(change=lambda source, exported, witness: (
            exported / "i5-native/128-util_80/phase.json"
        ).unlink(), reason="export differs from source")

    def test_same_size_corruption(self):
        def corrupt(source, exported, witness):
            path = exported / "build.txt"
            original = path.read_bytes()
            path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
            self.assertEqual(path.stat().st_size, (source / "build.txt").stat().st_size)
        self.run_case(change=corrupt, reason="export differs from source")

    def test_semantically_corrupt_copies(self):
        def corrupt(source, exported, witness):
            for root in (source, exported):
                edit(root / "i5-native/128-saturation-1/phase.json",
                     lambda phase: phase["measurement"]["dispatch"]["reaps"].pop())
            self.assertEqual(inventory(source), inventory(exported))
            return observation(source)
        self.run_case(change=corrupt, reason="incomplete ID coverage")

    def test_missing_shared_snapshot(self):
        def partial(source, exported, witness):
            for root in (source, exported):
                (root / "native-after.json").unlink()
            return observation(source)
        self.run_case(change=partial, reason="required files")

    def test_measurement_killed_after_export(self):
        self.run_case(measure=CRASH, complete=False, reason="status -9")

    def test_measurement_failed_after_export(self):
        self.run_case(measure=ERROR, complete=False, reason="status 73")

    def test_foreign_registration(self):
        self.run_case(change=lambda source, exported, witness: dataclasses.replace(
            witness, registration_sha256="0" * 64), reason="wrong owner or session")


if __name__ == "__main__":
    unittest.main(verbosity=2)
