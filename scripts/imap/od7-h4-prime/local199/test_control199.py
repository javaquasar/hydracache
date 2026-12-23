"""Prove the idle controller can never select a legacy entry on success or error."""
import tempfile
from pathlib import Path
import unittest

from control199 import ARGS, TEST, run_idle, export, write


class ControllerTests(unittest.TestCase):
    def exercise(self, failure):
        calls = dict.fromkeys(("plan", "preload", "warmup", "snapshot", "get"), 0)
        opened = []

        def start(args, env, root, dest):
            opened.append(args[1])
            if args[1] != TEST:
                for key in calls:
                    calls[key] += 1
                return
            for name in ("commands", "results", "i5-native"):
                (root / name).mkdir()
            for step in ("placement", "init", "before", "after", "flush", "stop"):
                if step == failure:
                    write(root / "failed.json", {"stage": step})
                    raise ValueError(step)
            for i in range(3):
                write(root / "results" / f"ready-{i}.json", {})
            write(root / "idle199.json", {"issued": 0})
            if failure == "series":
                write(root / "h6-series.json", {})

        def transfer(root, diag, dest):
            if failure == "copy":
                raise OSError("copy failed")
            return export(root, diag, dest)

        with tempfile.TemporaryDirectory(dir="target/od7-pipeline-075/section-199") as path:
            root, diag, dest = [Path(path) / k for k in ("root", "diag", "dest")]
            for folder in (root, diag, dest):
                folder.mkdir()
            env = {"OD7_199_MODE": "idle199"}
            args = list(ARGS)
            if failure == "mixed":
                env["OD7_194_POSITION"] = "aa"
            if failure == "entry":
                args[1] = "imap_od7::i5::local189::local189_processes"

            def run():
                run_idle(args, env, root, diag, dest, start=start, transfer=transfer)

            if failure:
                with self.assertRaises((ValueError, OSError)):
                    run()
            else:
                run()
            self.assertEqual(opened, [] if failure in ("mixed", "entry") else [TEST])
            self.assertFalse(any(calls.values()))
            if failure in ("placement", "init", "before", "after", "flush", "stop"):
                self.assertTrue((dest / "evidence/failed.json").is_file())
            print("model", failure or "success", calls)

    def test_idle_only(self):
        for fault in (None, "entry", "mixed", "placement", "init", "before",
                      "after", "flush", "stop", "series", "copy"):
            with self.subTest(fault=fault):
                self.exercise(fault)

    def test_no_data_path_in_entry(self):
        probe = Path("crates/hydracache-server/tests/support/imap_od7_local199.rs").read_text()
        for forbidden in ("Session::", "Driver {", ".block(", "CellPlan", ".preload(",
                          "local190::snapshot", "run_pair_until", ".operation(", ".clients", ".get("):
            self.assertNotIn(forbidden, probe)
        self.assertIn("async fn local199_processes()", probe)


if __name__ == "__main__":
    unittest.main()
