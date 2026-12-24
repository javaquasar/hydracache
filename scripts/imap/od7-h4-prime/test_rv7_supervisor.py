"""Exercise the Linux V2 supervisor with local process simulators only."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, call, patch

import rv7_supervisor as supervision


RUN = "local-v2-supervisor-test"
REGISTRATION = "1" * 64
MANIFEST = (("fixture.json", 10, supervision.sha256(b"1234567890").hexdigest()),)
MANIFEST_SHA256 = supervision.manifest_digest(MANIFEST)
MEMBER = [sys.executable, "-c", "import time; time.sleep(120)"]
MEASUREMENT = [sys.executable, "-c", "pass"]


class SupervisorRevocationTests(unittest.TestCase):
    def test_stop_during_presignal_io_withholds_current_and_remaining_signals(self):
        for operation in ("trees", "journal"):
            for slot in range(3):
                with self.subTest(operation=operation, slot=slot), tempfile.TemporaryDirectory() as scratch:
                    self.check_late_stop(Path(scratch), operation, slot)

    def check_late_stop(self, root, operation, slot):
        source, exported = root / "source", root / "export"
        for tree in (source, exported):
            tree.mkdir()
            (tree / "fixture.json").write_bytes(b"1234567890")
        journal = root / "supervisor.jsonl"
        stop = root / "stop"
        owner = supervision.Supervisor(run_id=RUN, registration_sha256=REGISTRATION,
                                       disposable_synthetic=True, journal=journal)
        owner._state = "measurement_complete"
        sigkill = getattr(signal, "SIGKILL", 9)
        for index in range(3):
            process = Mock(pid=100 + index)
            process.poll.return_value = None
            process.wait.return_value = -sigkill
            pidfd = Mock(closed=False)
            pidfd.fileno.return_value = 200 + index
            owner._members.append(supervision._Member(process, pidfd))

        checks = 0

        def require_enabled():
            if stop.exists():
                raise ValueError("stop requested")

        def guard():
            nonlocal checks
            require_enabled()
            checks += 1

        def revoke_during(current):
            if current == operation and checks == slot + 1:
                stop.touch()

        file_state = supervision._file_state

        def walk(*trees):
            sealed = file_state(*trees)
            revoke_during("trees")
            return sealed

        require_journal = owner._require_journal

        def read_journal():
            require_journal()
            revoke_during("journal")

        with journal.open("x+b", buffering=0) as owner._journal, \
                patch.object(owner, "_verified_export", return_value={"manifest": MANIFEST}), \
                patch.object(supervision, "_file_state", side_effect=walk), \
                patch.object(owner, "_require_journal", side_effect=read_journal), \
                patch.object(signal, "SIGKILL", sigkill, create=True), \
                patch.object(signal, "pidfd_send_signal", create=True) as sender:
            report = owner.finish(source, exported, object(), guard=guard, between_signals=guard,
                                  check_revocation=require_enabled)

        self.assertTrue(stop.is_file())
        expected_signals = [call(200 + index, sigkill) for index in range(slot)]
        self.assertEqual((sender.call_args_list, report["outcome"]), (expected_signals, supervision.Q4))
        self.assertIn("stop requested", report["reason"])
        self.assertEqual([row["slot"] for row in report["termination"]], list(range(slot)))
        events = [json.loads(row) for row in journal.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([e["slot"] for e in events if e["event"] == "member_termination"],
                         list(range(slot)))
        self.assertEqual(events[-1]["event"], "q4")
        for member in owner._members[slot:]:
            member.process.wait.assert_not_called()
            member.pidfd.close.assert_not_called()


@unittest.skipUnless(hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"),
                     "Linux pidfds required for the subprocess simulator")
class SupervisorTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.journal = self.root / "supervisor.jsonl"
        for folder in ("source", "export"):
            (self.root / folder).mkdir()
            (self.root / folder / "fixture.json").write_bytes(b"1234567890")
        self.witness = object()

    def owner(self, disposable=True):
        owner = supervision.Supervisor(run_id=RUN, registration_sha256=REGISTRATION,
                                       disposable_synthetic=disposable, journal=self.journal)
        self.addCleanup(self.cleanup_simulators, owner)
        return owner

    @staticmethod
    def cleanup_simulators(owner):
        # Test-only disposal of the simulator children, including members held under Q4.
        owner._close_journal()
        processes = [member.process for member in owner._members]
        if owner._measurement is not None:
            processes.append(owner._measurement)
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=3)
        for member in owner._members:
            if member.pidfd is not None:
                member.pidfd.close()

    def started(self):
        owner = self.owner()
        self.assertTrue(owner.start_members([MEMBER] * 3))
        self.assertEqual(len(set(owner.member_pids)), 3)
        return owner

    def measured(self):
        owner = self.started()
        self.assertTrue(owner.run_measurement(MEASUREMENT))
        return owner

    def receipt(self, owner, **overrides):
        return {
            "run_id": RUN, "registration_sha256": REGISTRATION, "member_pids": owner.member_pids,
            "files": 1, "issued": 1, "terminal": 1, "active": 0, "release_eligible": False,
            "manifest_sha256": MANIFEST_SHA256, "manifest": MANIFEST,
            **overrides,
        }

    def read_journal(self):
        return [json.loads(row) for row in self.journal.read_text(encoding="utf-8").splitlines()]

    def finish(self, owner):
        return owner.finish(self.root / "source", self.root / "export", self.witness)

    def assert_q4(self, owner):
        report = self.finish(owner)
        self.assertEqual(report["outcome"], supervision.Q4)
        self.assertEqual(report["member_pids"], owner.member_pids)
        for member in owner._members:
            self.assertIsNone(member.process.poll())
            if member.pidfd is not None:
                self.assertFalse(member.pidfd.closed)
        return report

    def test_force_end_requires_fresh_readback_and_is_recorded_once(self):
        owner = self.measured()
        receipt = self.receipt(owner)
        real_signal = signal.pidfd_send_signal

        def verify(source, exported, **context):
            self.assertEqual(context, {"run_id": RUN, "registration_sha256": REGISTRATION,
                                       "member_pids": owner.member_pids, "witness": self.witness})
            self.assertEqual((source, exported), (self.root / "source", self.root / "export"))
            self.assertEqual(self.read_journal()[-1]["event"], "measurement_exited")
            for member in owner._members:
                self.assertIsNone(member.process.poll())
                self.assertEqual(os.getpid(), self.parent_pid(member.process.pid))
            self.assertNotIn(owner._measurement.pid, owner.member_pids)
            return receipt

        def record_seen_before_signal(fd, sig):
            events = self.read_journal()
            authorized, = [event for event in events if event["event"] == "termination_authorized"]
            self.assertEqual(authorized["receipt"]["manifest_sha256"], MANIFEST_SHA256)
            self.assertEqual(authorized["receipt"]["manifest"], [list(MANIFEST[0])])
            real_signal(fd, sig)

        with patch.object(supervision, "verify", side_effect=verify) as reader, \
                patch.object(signal, "pidfd_send_signal", side_effect=record_seen_before_signal) as sender:
            report = self.finish(owner)
            self.assertEqual(self.finish(owner), report)
            reader.assert_called_once()
            self.assertEqual(sender.call_count, 3)
        self.assertEqual(report["outcome"], supervision.FORCED_END)
        self.assertEqual([row["pid"] for row in report["termination"]], list(owner.member_pids))
        self.assertEqual([row["returncode"] for row in report["termination"]], [-signal.SIGKILL] * 3)
        self.assertTrue(all(member.pidfd.closed for member in owner._members))
        self.assertEqual(self.read_journal()[-1]["outcome"], supervision.FORCED_END)

    @staticmethod
    def parent_pid(pid):
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        return int(stat.rsplit(") ", 1)[1].split()[1])

    def test_nonzero_measurement_exit_retains_the_members(self):
        self.measurement_failed("raise SystemExit(17)", "17")

    def test_killed_measurement_retains_the_members(self):
        self.measurement_failed("import os, signal; os.kill(os.getpid(), signal.SIGKILL)", "-9")

    def test_auto_reaped_measurement_without_known_status_retains_members(self):
        owner = self.started()
        prior = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
        try:
            with patch.object(supervision, "verify") as reader, patch.object(signal, "pidfd_send_signal") as sender:
                self.assertFalse(owner.run_measurement([sys.executable, "-c", "raise SystemExit(17)"]))
                self.assertIn("status unavailable", self.assert_q4(owner)["reason"])
                reader.assert_not_called()
                sender.assert_not_called()
        finally:
            signal.signal(signal.SIGCHLD, prior)

    def measurement_failed(self, script, status):
        owner = self.started()
        with patch.object(supervision, "verify") as reader, patch.object(signal, "pidfd_send_signal") as sender:
            self.assertFalse(owner.run_measurement([sys.executable, "-c", script]))
            self.assertIn(f"status {status}", self.assert_q4(owner)["reason"])
            reader.assert_not_called()
            sender.assert_not_called()
        self.assertEqual(self.read_journal()[-1]["event"], "q4")

    def test_missing_export_retains_the_members(self):
        owner = self.measured()
        with patch.object(supervision, "verify", side_effect=FileNotFoundError("missing V2 receipt")), \
                patch.object(signal, "pidfd_send_signal") as sender:
            self.assertIn("missing V2 receipt", self.assert_q4(owner)["reason"])
            sender.assert_not_called()

    def test_loss_during_journal_write_prevents_first_signal(self):
        owner = self.measured()
        original = owner._record

        def delayed_record(event, **fields):
            original(event, **fields)
            if event == "termination_authorized":
                (self.root / "export/fixture.json").unlink()

        with patch.object(supervision, "verify", return_value=self.receipt(owner)), \
                patch.object(owner, "_record", side_effect=delayed_record), \
                patch.object(signal, "pidfd_send_signal") as sender:
            self.assert_q4(owner)
            sender.assert_not_called()
        self.assertEqual(self.read_journal()[-1]["event"], "q4")

    def test_loss_during_final_observation_prevents_first_signal(self):
        owner = self.measured()
        with patch.object(supervision, "verify", return_value=self.receipt(owner)), \
                patch.object(signal, "pidfd_send_signal") as sender:
            result = owner.finish(self.root / "source", self.root / "export", self.witness,
                                  before_signal=lambda: (self.root / "export/fixture.json").unlink())
            self.assertEqual(result["outcome"], supervision.Q4)
            sender.assert_not_called()

    def test_loss_during_counter_guard_prevents_first_signal(self):
        owner = self.measured()
        with patch.object(supervision, "verify", return_value=self.receipt(owner)), \
                patch.object(signal, "pidfd_send_signal") as sender:
            result = owner.finish(self.root / "source", self.root / "export", self.witness,
                                  guard=lambda: (self.root / "export/fixture.json").unlink())
            self.assertEqual(result["outcome"], supervision.Q4)
            sender.assert_not_called()

    def test_reader_digest_cannot_disagree_with_manifest(self):
        owner = self.measured()
        receipt = self.receipt(owner, manifest_sha256="7" * 64)
        with patch.object(supervision, "verify", return_value=receipt), \
                patch.object(signal, "pidfd_send_signal") as sender:
            self.assert_q4(owner)
            sender.assert_not_called()

    def test_mismatched_hash_retains_the_members(self):
        owner = self.measured()
        with patch.object(supervision, "verify", side_effect=ValueError("copy SHA-256 mismatch")), \
                patch.object(signal, "pidfd_send_signal") as sender:
            self.assertIn("SHA-256 mismatch", self.assert_q4(owner)["reason"])
            sender.assert_not_called()

    def test_receipt_with_incomplete_drain_cannot_authorize_stop(self):
        owner = self.measured()
        with patch.object(supervision, "verify", return_value=self.receipt(owner, active=1, terminal=0)), \
                patch.object(signal, "pidfd_send_signal") as sender:
            self.assert_q4(owner)
            sender.assert_not_called()

    def test_receipt_for_other_members_cannot_authorize_stop(self):
        owner = self.measured()
        with patch.object(supervision, "verify", return_value=self.receipt(owner, member_pids=(1, 2, 3))), \
                patch.object(signal, "pidfd_send_signal") as sender:
            self.assert_q4(owner)
            sender.assert_not_called()

    def test_member_exit_during_readback_leaves_other_members_running(self):
        owner = self.measured()

        def verify(*args, **kwargs):
            process = owner._members[1].process
            process.kill()
            process.wait(timeout=3)
            return self.receipt(owner)

        with patch.object(supervision, "verify", side_effect=verify), \
                patch.object(signal, "pidfd_send_signal") as sender:
            report = self.finish(owner)
            self.assertEqual(report["outcome"], supervision.Q4)
            sender.assert_not_called()
        self.assertIsNone(owner._members[0].process.poll())
        self.assertIsNone(owner._members[2].process.poll())

    def test_receipt_cannot_authorize_stop_before_measurement_exit(self):
        owner = self.started()
        with patch.object(supervision, "verify", return_value=self.receipt(owner)) as reader, \
                patch.object(signal, "pidfd_send_signal") as sender:
            self.assert_q4(owner)
            reader.assert_not_called()
            sender.assert_not_called()

    def test_partial_start_retains_the_started_member(self):
        owner = self.owner()
        with patch.object(supervision, "verify") as reader, patch.object(signal, "pidfd_send_signal") as sender:
            self.assertFalse(owner.start_members([MEMBER, [self.root / "missing-program"], MEMBER]))
            self.assertEqual(len(owner.member_pids), 1)
            self.assertFalse(owner.run_measurement(MEASUREMENT))
            self.assert_q4(owner)
            reader.assert_not_called()
            sender.assert_not_called()

    def test_pidfd_open_failure_retains_the_started_member_without_a_signal(self):
        owner = self.owner()
        with patch.object(os, "pidfd_open", side_effect=OSError("pidfd acquisition failed")), \
                patch.object(signal, "pidfd_send_signal") as sender:
            self.assertFalse(owner.start_members([MEMBER] * 3))
            self.assertEqual(len(owner.member_pids), 1)
            self.assertIn("pidfd acquisition failed", self.assert_q4(owner)["reason"])
            self.assertIsNone(owner._members[0].pidfd)
            sender.assert_not_called()

    def test_journal_write_failure_retains_members(self):
        owner = self.measured()
        with patch.object(supervision, "verify", return_value=self.receipt(owner)), \
                patch.object(os, "fsync", side_effect=OSError("journal sync failed")), \
                patch.object(signal, "pidfd_send_signal") as sender:
            report = self.assert_q4(owner)
            self.assertIn("journal sync failed", report["journal_error"])
            sender.assert_not_called()

    def test_overwritten_journal_with_same_inode_and_length_retains_members(self):
        owner = self.measured()
        before = self.journal.stat()
        self.journal.write_bytes(b"x" * before.st_size)
        after = self.journal.stat()
        self.assertTrue(os.path.samestat(before, after))
        self.assertEqual(before.st_size, after.st_size)
        with patch.object(supervision, "verify", return_value=self.receipt(owner)), \
                patch.object(signal, "pidfd_send_signal") as sender:
            report = self.assert_q4(owner)
            self.assertIn("journal contents changed", report["reason"])
            sender.assert_not_called()

    def test_signal_failure_withholds_later_signals_and_prevents_replay(self):
        owner = self.measured()
        with patch.object(supervision, "verify", return_value=self.receipt(owner)) as reader, \
                patch.object(signal, "pidfd_send_signal", side_effect=PermissionError("signal refused")) as sender:
            report = self.assert_q4(owner)
            self.assertEqual(self.finish(owner), report)
            self.assertEqual(report["termination"], [{"slot": 0, "pid": owner.member_pids[0],
                                                      "signal": "SIGKILL", "signal_sent": False,
                                                      "returncode": None}])
            reader.assert_called_once()
            sender.assert_called_once()

    def test_simultaneous_finish_runs_one_verification_and_sends_one_signal_per_member(self):
        owner = self.measured()
        reader_entered = Event()
        second_started = Event()

        def verify(*args, **kwargs):
            reader_entered.set()
            if not second_started.wait(timeout=3):
                raise TimeoutError("the second finish request did not start")
            return self.receipt(owner)

        def second_finish():
            second_started.set()
            return self.finish(owner)

        with patch.object(supervision, "verify", side_effect=verify) as reader, \
                patch.object(signal, "pidfd_send_signal", wraps=signal.pidfd_send_signal) as sender, \
                ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.finish, owner)
            self.assertTrue(reader_entered.wait(timeout=3))
            second = pool.submit(second_finish)
            self.assertEqual(first.result(timeout=3), second.result(timeout=3))
            self.assertEqual(first.result()["outcome"], supervision.FORCED_END)
            reader.assert_called_once()
            self.assertEqual(sender.call_count, 3)

    def test_existing_journal_cannot_be_reused(self):
        owner = self.owner()
        self.journal.write_text("existing record", encoding="utf-8")
        self.assertFalse(owner.start_members([MEMBER] * 3))
        self.assert_q4(owner)
        self.assertEqual(owner.member_pids, ())
        self.assertEqual(self.journal.read_text(encoding="utf-8"), "existing record")

    def test_product_and_non_disposable_runs_cannot_start(self):
        owner = self.owner(disposable=False)
        with patch.object(owner, "_spawn") as spawn:
            self.assertFalse(owner.start_members([MEMBER] * 3))
            self.assert_q4(owner)
            spawn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
