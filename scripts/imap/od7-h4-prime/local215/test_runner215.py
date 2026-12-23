"""Controller-only fault checks. No sockets or subprocesses."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import runner215 as r

ROOT = Path(__file__).resolve().parents[4]/"target/od7-pipeline-075"


class RunnerTests(unittest.TestCase):
    def test_application_counter_is_per_slot(self):
        r.no_submissions(dict(submitted_by_slot=[0]*3, issued_gets=0))
        for values in ([0, 0], [False, 0, 0], [0, 1, 0]):
            with self.assertRaises(ValueError):
                r.no_submissions(dict(submitted_by_slot=values, issued_gets=0))

    def test_release_before_wait(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            target = Path(folder)
            child = Mock(returncode=0)
            child.poll.side_effect = [None, 0]
            facts = {}
            def waited(timeout):
                self.assertTrue((target/"release").is_file())
            child.wait.side_effect = waited
            r.release_process(child, target, facts)
            self.assertLessEqual(facts["release_ns"], facts["helper_exit_ns"])
            child.kill.assert_not_called()

    def test_stalled_helper_is_reaped_on_timeout(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            child = Mock(returncode=-9)
            child.poll.return_value = None
            child.wait.side_effect = [subprocess.TimeoutExpired("sdk", 1), -9]
            facts = {}
            self.assertRaises(subprocess.TimeoutExpired, r.release_process, child, Path(folder), facts, 1)
            child.kill.assert_called_once()
            self.assertTrue(facts["forced_helper_stop"])
            self.assertEqual(facts["helper_exit"], -9)

    def test_unreadable_fd_is_not_absence(self):
        with patch.object(Path, "iterdir", return_value=[Path("unused")]), \
             patch.object(r.os, "readlink", side_effect=PermissionError()):
            self.assertRaises(PermissionError, r.sockets, 1)

    def test_space_gate(self):
        with patch.object(r.shutil, "disk_usage", return_value=Mock(free=r.RESERVE-1)):
            self.assertRaisesRegex(ValueError, "reserve", r.reserve, ROOT, ROOT)

    def test_foreign_build_never_reaches_startup(self):
        with patch.object(r, "build_checks", return_value={"source": 1}), \
             patch.object(r.ctl, "run_mode") as server:
            self.assertRaisesRegex(ValueError, "unregistered_build", r.run, ROOT, ROOT, ROOT, "0"*64)
            server.assert_not_called()
