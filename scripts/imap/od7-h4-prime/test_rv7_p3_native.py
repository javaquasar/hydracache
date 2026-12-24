"""V4.4 policy controls. No member, RPC or application request is launched here."""
import copy
import os
from pathlib import Path
import signal
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

import rv7_p3_native as native


class NativeTests(unittest.TestCase):
    def setUp(self):
        self.profile = dict(run_id="1" * 32, registration_sha256="a" * 64, mode="p3")
        self.pids = (1, 2, 3)
        self.event = dict(event="identity", sdk=copy.deepcopy(native.ZERO), at_ns=100,
                          member_pids=list(self.pids), run_id=self.profile["run_id"],
                          registration_sha256=self.profile["registration_sha256"])

    def test_literal_no_workload_scope(self):
        cmd = native.helper(Path("/test"), Path("/run"), self.profile, self.pids)
        self.assertEqual(cmd.argv[1:], ["--ignored", "--exact", "od7_p3_connect_only",
                                       "--nocapture", "--test-threads=1"])
        self.assertEqual(cmd.env["OD7_RV7_V3_MODE"], "connect-only")
        self.assertEqual(cmd.env["OD7_RV7_V3_ADMISSION"], "disposable-connect-only")
        self.assertNotIn("OD7_RV7_V3_TIMER_CPU", cmd.env)
        for profile, pids in [(dict(self.profile, mode="sequential"), self.pids),
                              (self.profile, (1, 1, 3))]:
            with self.assertRaises(ValueError):
                native.helper(Path("/test"), Path("/run"), profile, pids)

    def test_native_source_pins_include_both_sides(self):
        names = {Path(key).name for key in native.sources()}
        self.assertTrue({"Cargo.lock", "od7_v3_connect_only.rs", "od7_grid189.rs",
                         "rv7_p3_native_probe.py", "rv7_p3_native.py"}.issubset(names))

    def test_physical_backing_floor_includes_both_roles(self):
        import rv7_p3_space as space
        here = Path(__file__).parent
        required = space.estimate(here, here, 1)["volumes"][0]["required_bytes"]
        with patch.object(space, "_available_bytes", return_value=required - 1):
            with self.assertRaises(ValueError):
                native.resources(here, here)

    def test_no_unknown_barrier_or_extra_fields(self):
        native.check_event(self.event, "identity", self.profile, self.pids, 101)
        with self.assertRaises(ValueError):
            native.check_event(dict(self.event, preload=True), "identity", self.profile, self.pids, 101)
        with self.assertRaises(ValueError):
            native.check_event(self.event, "issued", self.profile, self.pids, 101)

    def test_expired_ack(self):
        for now in (99, 100 + native.DEADLINE):
            with self.assertRaises(ValueError):
                native.check_event(self.event, "identity", self.profile, self.pids, now)

    def test_wrong_member_order(self):
        with self.assertRaises(ValueError):
            native.check_event(self.event, "identity", self.profile, self.pids[::-1], 101)

    def test_reject_issuance_even_if_completed(self):
        self.event["sdk"][1].update(submitted=1, completed=1)
        with self.assertRaises(ValueError):
            native.check_event(self.event, "identity", self.profile, self.pids, 101)

    def test_zero_bool_is_not_a_counter(self):
        self.event["sdk"][0]["failed"] = False
        with self.assertRaises(ValueError):
            native.check_event(self.event, "identity", self.profile, self.pids, 101)

    def test_nonempty_commands_or_i5(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            for name in ("commands", "i5-native", "results", "listeners"):
                (root / name).mkdir()
            for name in ("results", "listeners"):
                for slot in range(3):
                    (root / name / f"ready-{slot}.json").touch()
            native.quiet(root)
            for name in ("commands", "i5-native", "results", "listeners"):
                path = root / name / "unexpected.json"
                path.touch()
                with self.assertRaises(ValueError):
                    native.quiet(root)
                path.unlink()

    def test_corruption_after_readback(self):
        with tempfile.TemporaryDirectory() as work:
            source, copy_path = Path(work) / "proof", Path(work) / "copy"
            native.v3.write_new(source, dict(x=1))
            pin = native.saved_copy(source, copy_path)
            native.verify_copies(source, copy_path, pin)
            with self.assertRaises(ValueError):
                native.verify_copies(source, source, pin)
            copy_path.write_bytes(b"changed")
            with self.assertRaises(ValueError):
                native.verify_copies(source, copy_path, pin)

    def test_finish_empty_rechecks_each_stop_marker_after_the_last_journal_read(self):
        for marker in ("run/stop", "run/private/s2/stop"):
            for slot in range(3):
                with self.subTest(marker=marker, slot=slot), tempfile.TemporaryDirectory() as work:
                    self.check_late_native_stop(Path(work), marker, slot)

    def check_late_native_stop(self, work, marker, revoked_slot):
        owner = native.NativeOwner(run_id=self.profile["run_id"],
                                   registration_sha256=self.profile["registration_sha256"],
                                   disposable_synthetic=True, journal=work / "owner.jsonl")
        owner.root, owner.dest = work / "run", work / "export"
        (owner.root / "private/s2").mkdir(parents=True)
        owner.dest.mkdir()
        (work / "connect.log").write_text(f"{native.TEST}\ntest result: ok. 1 passed\n")
        admission = owner.dest / "admission.json"
        admission.write_text("{}\n")
        owner.admission_hash = native.v3.digest(admission)
        owner._state = "measurement_complete"
        owner._measurement = SimpleNamespace(returncode=0)
        owner.metrics = Mock()
        roster = [{"slot": slot} for slot in range(3)]
        owner.data = {"roster": {"members": roster}}
        owner.lanes = [(pid, 4, pid, 100) for pid in self.pids]
        sigkill = getattr(signal, "SIGKILL", 9)
        for pid in self.pids:
            process = Mock(pid=pid)
            process.poll.return_value = None
            process.wait.return_value = -sigkill
            pidfd = Mock(closed=False)
            pidfd.fileno.return_value = 200 + pid
            owner._members.append(SimpleNamespace(process=process, pidfd=pidfd))

        real_read_text = Path.read_text

        def read_text(path, *args, **kwargs):
            if path.name == "stat" and "task" in path.parts:
                return "member (reactor) " + "0 " * 19 + "100"
            return real_read_text(path, *args, **kwargs)

        stop = work / marker
        journal_reads = 0

        def read_journal():
            nonlocal journal_reads
            if journal_reads == revoked_slot:
                stop.touch()
            journal_reads += 1

        # Keep the actual finish/termination path, with no live processes or reactor lookups.
        with patch.object(owner, "snapshot"), \
                patch.object(owner, "guard", side_effect=lambda: native._check_markers(work)), \
                patch.object(owner, "_record"), \
                patch.object(owner, "_require_journal", side_effect=read_journal), \
                patch.object(native, "primary", return_value={}), \
                patch.object(native, "verify_bundle"), patch.object(native, "check_samples"), \
                patch.object(native.admin, "member", side_effect=lambda slot, _: roster[slot]), \
                patch.object(Path, "read_text", read_text), \
                patch.object(os, "sched_getaffinity", return_value={4}, create=True), \
                patch.object(signal, "SIGKILL", sigkill, create=True), \
                patch.object(signal, "pidfd_send_signal", create=True) as sender:
            with self.assertRaisesRegex(ValueError, "V2 stop marker"):
                owner.finish_empty()
            expected_signals = [call(200 + pid, sigkill) for pid in self.pids[:revoked_slot]]
            self.assertEqual(sender.call_args_list, expected_signals)

        self.assertTrue(stop.is_file())
        self.assertEqual(journal_reads, revoked_slot + 1)
        self.assertEqual([row["slot"] for row in owner._termination], list(range(revoked_slot)))
        self.assertEqual([row["returncode"] for row in owner._termination], [-sigkill] * revoked_slot)
        for member in owner._members[:revoked_slot]:
            member.process.wait.assert_called_once()
        for member in owner._members[revoked_slot:]:
            member.process.wait.assert_not_called()
        for member in owner._members:
            member.pidfd.close.assert_not_called()

    @unittest.skipUnless(os.path.exists("/proc/self/fd"), "Linux procfs")
    def test_self_fd_scan_retains_directory_handle(self):
        for _ in range(10):
            count, _ = native.NativeProbe()._sockets(Path(f"/proc/{os.getpid()}"))
            self.assertGreater(count, 0)
