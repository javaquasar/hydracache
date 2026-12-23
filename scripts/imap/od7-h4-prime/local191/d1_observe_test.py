"""Dry checks of wait4 accounting and the counterbalanced control schedule."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import d1_observe


class ObservationTests(unittest.TestCase):
    def test_wait4_reports_exit_pid_switches_and_sampling(self):
        for sample in (False, True):
            data = {}
            with tempfile.TemporaryFile() as output:
                proc = d1_observe.observed_run(
                    [sys.executable, "-c", "import time; time.sleep(.025); raise SystemExit(4)"],
                    env=None, stdout=output, stderr=subprocess.STDOUT, timeout=1,
                    result=data, sample=sample)
            self.assertEqual(proc.returncode, 4)
            self.assertGreater(data["pid"], 0)
            self.assertGreater(data["voluntary"], 0)
            self.assertFalse(data["timed_out"])
            self.assertEqual(bool(data["task_observations"]), sample)
            self.assertGreater(data["runtime_ns"], 0)

    def test_timeout_preserves_wait4_result(self):
        with tempfile.TemporaryFile() as output:
            data = {}
            with self.assertRaises(subprocess.TimeoutExpired):
                d1_observe.observed_run(
                    [sys.executable, "-c", "import time; time.sleep(2)"],
                    env=None, stdout=output, stderr=subprocess.STDOUT,
                    timeout=0.1, result=data, sample=False)
            self.assertEqual(data["code"], -9)
            self.assertTrue(data["timed_out"])

    def test_controls_preserve_rates_binaries_and_order(self):
        series = []

        def observe(build, out, role, size, count, warmup, rate, cpu, *, sample):
            self.assertEqual((build, role, count, warmup), (Path("build"), "b74", 25000, 4000))
            series.append((out.parts[-3], out.parts[-2], size, rate, cpu, sample))

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            with patch.object(d1_observe.d1_run, "read", return_value={"saturation_ops_per_sec": 400}), \
                 patch.object(d1_observe.d1_run, "write"):
                d1_observe.controls(Path("build"), path, path / "control", 7, 6, observe)
        self.assertEqual(len(series), 48)
        for start in range(0, 48, 4):
            rows = series[start:start+4]
            key, mode, _, rate, _, _ = rows[0]
            self.assertTrue(all(x[:4] == rows[0][:4] for x in rows))
            self.assertEqual(rate, {"inflight_1": 0, "util_50": 200, "util_80": 320}[key.split("-")[1]])
            cfg = [x[-2:] for x in rows]
            self.assertEqual(cfg, list(reversed(cfg)))
            self.assertNotEqual(cfg[0], cfg[1])
            self.assertEqual(sorted(set(cfg)), [(6, False), (7, False)] if mode == "placement"
                             else [(7, False), (7, True)])


if __name__ == "__main__":
    unittest.main()
