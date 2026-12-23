"""Exercise the actual launcher with an inert fixture double and real file export."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import subprocess as sp

from control200 import wait_child, ARGS, BASE, TEST, run_once, sha, write


class SingleBlockTests(unittest.TestCase):
    def exercise(self, fault=None):
        with tempfile.TemporaryDirectory(dir=BASE) as folder:
            root, diag, dest = [Path(folder) / k for k in ("root", "diag", "dest")]
            for location in (root, diag, dest):
                location.mkdir()
            cfg = dict(position="cpu200", blocks=["OFF"], release_eligible=False)
            if fault == "position":
                cfg["position"] = "aa"
            if fault in ("second", "marked"):
                cfg["blocks"] = ["OFF", "OFF"] if fault == "second" else ["ON"]
            write(root / "cpu200-registration.json", cfg)
            write(dest / "registration.json", cfg)
            env = dict(OD7_200_PIN=sha(dest / "registration.json"), OD7_200_MODE="cpu200")
            if fault == "pin":
                env["OD7_200_PIN"] = "0"*64
            if fault == "mixed":
                env["OD7_199_MODE"] = "idle199"
            args = list(ARGS)
            if fault == "entry":
                args[1] = "imap_od7::i5::local189::local189_processes"
            seen = []

            def stub(argv, _, work, target):
                self.assertEqual(argv, ARGS)
                seen.append(argv[1])
                cpu = work / "cpu-198"
                cpu.mkdir()
                if fault == "init":
                    write(cpu / "init.json", {"error": "observer not ready"})
                    raise ValueError("observer refused")
                block = work / "block-001"
                block.mkdir()
                write(block / "phase.json", {"model": True, "ids": [0, 1]})
                if fault == "after":
                    raise ValueError("after reply lost")
                write(cpu / "calibration-index.json", {})
                write(work / "calibration200.json", {})
                if fault == "extra":
                    (work / "block-002").mkdir()
                if fault == "series":
                    write(work / "h6-series.json", {})

            def run():
                run_once(args, env, root, diag, dest, start=stub)

            if fault:
                with self.assertRaises((ValueError, OSError)):
                    run()
            else:
                run()
            if fault in ("second", "marked", "position", "pin", "entry", "mixed"):
                self.assertEqual(seen, [])
                return
            self.assertEqual(seen, [TEST])
            self.assertTrue((dest / "export.json").is_file())
            if fault == "init":
                self.assertFalse((dest / "evidence/block-001").exists())
            else:
                self.assertEqual(sha(dest / "evidence/block-001/phase.json"), sha(root / "block-001/phase.json"))
            with self.assertRaises(FileExistsError):
                run()
            self.assertEqual(seen, [TEST])

    def test_interruption_preserves_prefix_before_export(self):
        for interrupt in ("flag", "keyboard", "timeout"):
            with tempfile.TemporaryDirectory(dir=BASE) as folder:
                root, diag, dest = [Path(folder) / k for k in ("root", "diag", "dest")]
                for path in (root, diag, dest):
                    path.mkdir()
                cfg = dict(position="cpu200", blocks=["OFF"], release_eligible=False)
                write(root / "cpu200-registration.json", cfg)
                write(dest / "registration.json", cfg)
                env = dict(OD7_200_PIN=sha(dest / "registration.json"), OD7_200_MODE="cpu200")
                child, helper = Mock(pid=999), Mock()
                child.poll.return_value = helper.poll.return_value = None
                waits = []

                def finish(timeout=None):
                    self.assertTrue((root / "stop").exists())
                    waits.append(timeout)
                    if timeout and interrupt == "timeout":
                        raise sp.TimeoutExpired("dummy", timeout)
                    if timeout:
                        write(root / "partial.json", {"phase": "saved"})

                child.wait.side_effect = finish

                def start(*args):
                    wait_child(child, helper, root, float("inf"), [] if interrupt == "keyboard" else [15])
                    raise ValueError("cancelled")

                with patch("control200.signal.SIGKILL", 9, create=True), patch("control200.time.sleep", side_effect=KeyboardInterrupt), patch("control200.os.killpg", create=True) as kill:
                    with self.assertRaises((ValueError, KeyboardInterrupt)):
                        run_once(ARGS, env, root, diag, dest, start=start)
                    self.assertEqual(kill.call_count, int(interrupt == "timeout"))
                self.assertEqual(waits[0], 20)
                self.assertTrue((dest / "evidence/stop").exists())
                self.assertEqual((dest / "evidence/partial.json").exists(), interrupt != "timeout")

    def test_one_way_start_and_export(self):
        for fault in (None, "second", "marked", "position", "pin", "entry", "mixed",
                      "init", "after", "extra", "series"):
            with self.subTest(fault=fault):
                self.exercise(fault)


if __name__ == "__main__":
    unittest.main()
