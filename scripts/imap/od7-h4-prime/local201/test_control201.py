"""Exercise the actual launcher with an inert fixture double and real file export."""
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import Mock, patch
import subprocess as sp

from control201 import wait_child, ARGS, BASE, TEST, run_once, sha, write


def write_pin(path, data):
    write(path, data)
    return sha(path)


class SeriesTests(unittest.TestCase):
    def exercise(self, fault=None):
        with tempfile.TemporaryDirectory(dir=BASE) as folder:
            root, diag, dest = [Path(folder) / k for k in ("root", "diag", "dest")]
            for location in (root, diag, dest):
                location.mkdir()
            cfg = dict(position="cpu201", deadline_s=600, helper_cpu=list(range(8)), blocks=["OFF"] * 8, release_eligible=False)
            if fault == "position":
                cfg["position"] = "aa"
            if fault in ("second", "marked"):
                cfg["blocks"] = ["OFF", "OFF"] if fault == "second" else ["ON"]
            write(root / "cpu201-registration.json", cfg)
            write(dest / "registration.json", cfg)
            env = dict(OD7_201_PIN=sha(dest / "registration.json"), OD7_201_MODE="cpu201")
            if fault == "pin":
                env["OD7_201_PIN"] = "0"*64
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
                for i in range(2, 9):
                    (work / f"block-{i:03}").mkdir()
                    write(work / f"block-{i:03}/result.json", {"index": i})
                    if fault == "between" and i == 4:
                        raise ValueError("cancelled after block 4")
                index = {"init.json": write_pin(cpu / "init.json", {"init": True})}
                refs = []
                for i in range(1, 9):
                    block = work / f"block-{i:03}"
                    (block / "c1-off").mkdir()
                    ref = dict(index=i, marked=False, sha256=write_pin(block / "c1-off/h6-block.json", {"i": i}))
                    refs.append(ref)
                    (block / "result.json").write_text(json.dumps(ref))
                    (cpu / f"{i:03}").mkdir()
                    for k in ("prepared-controller", "controller"):
                        name = f"{i:03}/{k}.json"
                        index[name] = write_pin(cpu / name, {"i": i, "k": k})
                pin = write_pin(cpu / "series-index.json", index)
                write(work / "series201.json", {} if fault == "empty" else
                      dict(position="cpu201", release_eligible=False, aa_passed=None, blocks=refs,
                           diagnostic_pairs_passed=False, input_sha256=sha(target / "registration.json"),
                           cpu201_index_sha256=pin))
                if fault == "swap":
                    (cpu / "002/controller.json").write_bytes((cpu / "001/controller.json").read_bytes())
                if fault == "extra":
                    (work / "block-009").mkdir()
                if fault == "series":
                    write(work / "h6-series.json", {})

            def run():
                def partial(*_):
                    write(dest / "partial-copy.json", {"preserved": True})
                    raise OSError("copy interrupted")
                run_once(args, env, root, diag, dest, start=stub, cancelled=[15] if fault == "late" else [],
                         **({"transfer": partial} if fault == "copy" else {}))

            if fault:
                with self.assertRaises((ValueError, OSError)):
                    run()
            else:
                run()
            if fault in ("second", "marked", "position", "pin", "entry", "mixed"):
                self.assertEqual(seen, [])
                return
            self.assertEqual(seen, [TEST])
            if fault:
                self.assertTrue((dest / "interrupted.json").is_file())
            if fault == "copy":
                self.assertTrue((dest / "partial-copy.json").is_file())
                return
            self.assertTrue((dest / "export.json").is_file())
            if fault == "between":
                self.assertTrue((dest / "interrupted.json").is_file())
                self.assertTrue((dest / "evidence/block-004/result.json").is_file())
                self.assertFalse((root / "block-005").exists())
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
                cfg = dict(position="cpu201", deadline_s=600, helper_cpu=list(range(8)), blocks=["OFF"] * 8, release_eligible=False)
                write(root / "cpu201-registration.json", cfg)
                write(dest / "registration.json", cfg)
                env = dict(OD7_201_PIN=sha(dest / "registration.json"), OD7_201_MODE="cpu201")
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

                with patch("control201.signal.SIGKILL", 9, create=True), patch("control201.time.sleep", side_effect=KeyboardInterrupt), patch("control201.os.killpg", create=True) as kill:
                    with self.assertRaises((ValueError, KeyboardInterrupt)):
                        run_once(ARGS, env, root, diag, dest, start=start)
                    self.assertEqual(kill.call_count, int(interrupt == "timeout"))
                self.assertEqual(waits[0], 20)
                self.assertTrue((dest / "evidence/stop").exists())
                self.assertEqual((dest / "evidence/partial.json").exists(), interrupt != "timeout")

    def test_one_way_start_and_export(self):
        for fault in (None, "second", "marked", "position", "pin", "entry", "mixed",
                      "init", "after", "between", "extra", "series", "copy", "empty", "swap", "late"):
            with self.subTest(fault=fault):
                self.exercise(fault)


if __name__ == "__main__":
    unittest.main()
