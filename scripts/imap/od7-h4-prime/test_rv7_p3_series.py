"""Local-only durable dispatch and replay. No daemon, measurement binary or network."""
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import rv7_p3_series as series
import rv7_p3_space as space
from rv7_p3_receipt import verify_position
from rv7_p3_series import Series, fixed
from rv7_supervisor import Q4
from test_rv7_p3_receipt import ARCHIVES


class Simulation:
    def __init__(self, builds):
        self.builds = builds
        self.calls = []
        self.ranks = {}
        self.starts = {}
        self.outcome = series.FORCED_END
        self.override = {}

    def prepare(self, directory, position):
        directory.mkdir()
        (directory / "run").mkdir()
        profile = fixed.registration(dict(self.builds, run_id=f"{position:032x}",
                                         registration_sha256=f"{position:064x}"), position)
        return dict(profile, **self.override)

    def execute(self, directory, destination, profile):
        self.calls.append(profile["position"])
        destination.mkdir()
        for root in (directory, destination):
            (root / "sample").write_bytes(series._bytes(profile))
        return {"outcome": self.outcome}

    def verify(self, directory, destination, profile):
        raw = series._bytes(profile)
        if any((root / "sample").read_bytes() != raw for root in (directory, destination)):
            raise ValueError("model evidence mismatch")
        i = profile["position"]
        cells = {key: dict(rank=9900, p99_ns=self.ranks.get((i, key), 1000),
                           successful=10000, terminal=10000, completed_in_release_window=9997,
                           completed_in_drain=3) for key in fixed.LOADS}
        starts = {key: self.starts.get((i, key), int(profile["mode"] == "p3")) for key in fixed.COUNTS}
        return dict(cells=cells, early_starts=starts, manifest_sha256=series._sha(raw), simulated=True)


def _exit_at(record, pin, stage):
    controller = Series(record, pin)
    append = controller._append

    def interrupt(kind, *args, **kwargs):
        append(kind, *args, **kwargs)
        if kind == stage:
            os._exit(73)

    controller._append = interrupt
    controller.run(1, Simulation(record["builds"]))


@unittest.skipUnless(sys.platform == "linux", "requires Linux directory locks and fsync")
class SeriesTests(unittest.TestCase):
    def setUp(self):
        self.free = self.enterContext(patch.object(space, "_available_bytes", return_value=80 << 30))
        self.fresh()
        self.verify = self.enterContext(patch.object(series, "verify_position", side_effect=self.verify_model))
        self.live = self.enterContext(patch.object(series.v3, "execute",
                                                   side_effect=AssertionError("live execution")))

    def tearDown(self):
        self.live.assert_not_called()

    def verify_model(self, *args):
        return self.sim.verify(*args)

    def fresh(self, *, simulated=True):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.work, self.export = base / "work", base / "export"
        self.work.mkdir()
        self.export.mkdir()
        self.daemon, self.test = base / "daemon", base / "test"
        for path in (self.daemon, self.test):
            path.write_bytes(path.name.encode())
        self.record = series.registration("a" * 32, self.work, self.export,
                                          self.daemon, self.test, simulated=simulated)
        self.pin = hashlib.sha256(series._bytes(self.record)).hexdigest()
        self.sim = Simulation(self.record["builds"])
        self.open().create()

    def open(self):
        return Series(self.record, self.pin)

    def run_to(self, end):
        for i in range(1, end + 1):
            self.open().run(i, self.sim)

    def crash(self, stage):
        process = multiprocessing.get_context("fork").Process(target=_exit_at,
                                                              args=(self.record, self.pin, stage))
        process.start()
        process.join(20)
        self.assertEqual(process.exitcode, 73)
        process.close()

    def test_all_positions_reopen_and_contrasts(self):
        for i, t in zip(range(17, 21), (1000, 991, 903, 1001)):
            self.sim.ranks[i, "util_50"] = t
        self.sim.ranks[18, "inflight_1"] = 1050
        self.sim.ranks[19, "inflight_1"] = 1050
        self.sim.ranks[2, "util_80"] = 1050
        self.sim.ranks[16, "inflight_1"] = 950
        for i in range(1, 21):
            self.assertEqual(self.open().status()["next_position"], i)
            result = self.open().run(i, self.sim)
            self.assertEqual(result["aa_checks"], 3 * (min(16, i) // 2))
            self.assertEqual(len(result["p3_over_sequential"]), max(0, i // 2 - 8))
        status = self.open().status()
        self.assertIsNone(status["next_position"])
        self.assertFalse(status["release_eligible"])
        self.assertTrue(status["c1_within_guard"])
        self.assertEqual([row["util_50"] for row in status["p3_over_sequential"]],
                         [[991, 1000], [903, 1001]])
        self.assertEqual(status["paced"]["util_50"]["direction"], "lower")
        self.assertEqual(self.sim.calls, list(range(1, 21)))
        self.assertEqual([series.read(self.work / f"{1 + 4*i:02}.json")["capacity"]["remaining"]
                          for i in range(20)], list(range(20, 0, -1)))
        for i in (20, 21):
            with self.assertRaises(ValueError):
                self.open().run(i, self.sim)
        if os.getenv("RV7_INTEGRATION_ARTIFACT"):
            out = Path(os.environ["RV7_INTEGRATION_ARTIFACT"]) / "series-model"
            out.mkdir(parents=True)
            for path in [*self.work.glob("*.json"), *self.export.glob("*.sha256")]:
                shutil.copyfile(path, out / path.name)
            (out / "summary.json").write_bytes(series._bytes(dict(status, calls=self.sim.calls,
                                                 pin=self.pin, synthetic_capacity=True)))

    def test_no_effect_claim_without_overlap_or_consistent_direction(self):
        self.sim.ranks[18, "inflight_1"] = 1051
        self.sim.starts[19, "util_50"] = 0
        for label in fixed.COUNTS:
            self.sim.ranks[18, label] = 900
            self.sim.ranks[19, label] = 900
        self.sim.ranks[19, "util_80"] = 1100
        self.run_to(20)
        report = self.open().status()
        self.assertFalse(report["c1_within_guard"])
        for row in report["paced"].values():
            self.assertEqual(row["direction"], "inconclusive")

    def test_no_skip_no_retry_no_second_create(self):
        with self.assertRaises(ValueError):
            self.open().create()
        for i in (True, 1.0, 0, 2, 17, 21):
            with self.assertRaises(ValueError):
                self.open().run(i, self.sim)
        self.run_to(1)
        for i in (1, 3, 17):
            with self.assertRaises(ValueError):
                self.open().run(i, self.sim)
        self.assertEqual(self.sim.calls, [1])

    def test_every_aa_failure_terminal(self):
        for i in range(2, 17, 2):
            for label in fixed.LOADS:
                with self.subTest(i=i, label=label):
                    self.fresh()
                    self.sim.ranks[i, label] = 949 if i % 4 else 1051
                    with self.assertRaisesRegex(ValueError, "A/A failed"):
                        self.run_to(i)
                    self.assertEqual(self.open().status()["phase"], "stopped")
                    for n in (i, i + 1, 17):
                        with self.assertRaises(ValueError):
                            self.open().run(n, self.sim)
                    self.assertEqual(self.sim.calls, list(range(1, i + 1)))

    def test_lock_on_both_roots(self):
        import fcntl
        for path in (self.work, self.export):
            fd = os.open(path, os.O_DIRECTORY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                with self.assertRaises(BlockingIOError):
                    self.open().run(1, self.sim)
            finally:
                os.close(fd)
        self.assertFalse(self.sim.calls)

    def test_crash_before_ack_blocks_both_resume_and_reissue(self):
        for phase in ("reserved", "bound"):
            self.fresh()
            self.crash(phase)
            state = self.open().status()
            self.assertEqual(state["phase"], phase)
            self.assertIsNone(state["next_position"])
            with self.assertRaises(ValueError):
                self.open().recover()
            for i in (1, 2):
                with self.assertRaises(ValueError):
                    self.open().run(i, self.sim)

    def test_crash_after_return_rechecks_without_dispatch(self):
        self.crash("returned")
        self.assertTrue(self.open().status()["recoverable"])
        with self.assertRaises(ValueError):
            self.open().run(2, self.sim)
        self.assertEqual(self.open().recover()["checked"], 1)
        with self.assertRaises(ValueError):
            self.open().recover()
        self.open().run(2, self.sim)
        self.assertEqual(self.sim.calls, [2])

    def test_crash_after_acceptance(self):
        self.crash("accepted")
        self.assertEqual(self.open().status()["next_position"], 2)
        with self.assertRaises(ValueError):
            self.open().run(1, self.sim)
        self.open().run(2, self.sim)
        self.assertEqual(self.sim.calls, [2])

    def test_returned_archive_recovers_with_actual_v2_reader(self):
        archive = ARCHIVES / "sequential-accepted.zip"
        if not archive.is_file():
            self.skipTest("V4.1 archive unavailable")
        self.assertEqual(series._sha(archive.read_bytes()),
                         "7972f55cd76ecb3597d73904365b0fe31b72de4490212618e20a675870791fab")
        with ZipFile(archive) as source:
            profile = json.loads(source.read("owner-comparison.json"))

        class Replay:
            @staticmethod
            def prepare(directory, position):
                directory.mkdir()
                return profile

            @staticmethod
            def execute(directory, destination, profile):
                with ZipFile(archive) as source:
                    source.extractall(directory)
                (directory / "copy").rename(destination)
                return dict(outcome=series.FORCED_END)

        # The archived controls used historical V3 identities. No current P3 build claim.
        with patch.object(series, "_builds", return_value={k: profile[k] for k in fixed.BINARIES}):
            self.fresh()
            self.verify.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                self.open().run(1, Replay())
            self.verify.side_effect = verify_position
            self.assertEqual(self.open().recover()["checked"], 1)
            self.assertEqual(self.open().status()["next_position"], 2)
            row = series.read(self.work / "04.json")
            self.assertEqual(sum(r["terminal"] for r in row["result"]["cells"].values()), 30000)
            if os.getenv("RV7_INTEGRATION_ARTIFACT"):
                dest = Path(os.environ["RV7_INTEGRATION_ARTIFACT"]) / "recovered-archive.json"
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(series._bytes(row))
            with (self.export / "p01/comparison.json").open("ab") as stream:
                stream.write(b" ")
            with self.assertRaisesRegex(ValueError, "changed position evidence"):
                self.open().run(2, Replay())

    def test_q4_and_bad_receipt_stop(self):
        for q4 in (True, False):
            self.fresh()
            if q4:
                self.sim.outcome = Q4
            else:
                self.verify.side_effect = ValueError("bad receipt")
            with self.assertRaises(ValueError):
                self.run_to(1)
            self.assertEqual(self.open().status()["phase"], "stopped")
            with self.assertRaises(ValueError):
                self.open().recover()
            with self.assertRaises(ValueError):
                self.open().run(1, self.sim)
            self.assertEqual(self.sim.calls, [1])

    def test_no_live_fallback_or_mixed_evidence(self):
        self.fresh(simulated=False)
        with self.assertRaisesRegex(ValueError, "live dispatch"):
            self.run_to(1)
        self.assertFalse(self.sim.calls)
        self.fresh()
        self.verify.side_effect = lambda *args: dict(self.sim.verify(*args), simulated=False)
        with self.assertRaisesRegex(ValueError, "observation domain"):
            self.run_to(1)

    def test_independent_pin_and_binary_changes(self):
        with self.assertRaises(ValueError):
            Series(dict(self.record, order=["p3"] * 20), self.pin)
        self.run_to(1)
        for path in (self.daemon, self.test):
            original = path.read_bytes()
            path.write_bytes(original[::-1])
            with self.assertRaisesRegex(ValueError, "changed series inputs"):
                self.open().run(2, self.sim)
            path.write_bytes(original)
        self.assertEqual(self.sim.calls, [1])

    def test_identity_reuse_bad_mode_or_build_stops_before_issue(self):
        for key, value in (("run_id", f"{1:032x}"), ("registration_sha256", f"{1:064x}"),
                           ("member_binary_sha256", "d" * 64), ("mode", "p3")):
            self.fresh()
            self.run_to(1)
            self.sim.override[key] = value
            with self.assertRaises(ValueError):
                self.open().run(2, self.sim)
            self.assertEqual(self.sim.calls, [1])
            self.assertEqual(self.open().status()["phase"], "stopped")

    def test_missing_truncated_foreign_or_changed_evidence(self):
        for file in ("work/01.json", "export/04.sha256", "work/03.json", "work/10.json",
                     "work/p01/sample", "export/p01/sample", "work/p01/run/private/s2/stop"):
            self.fresh()
            self.run_to(1)
            path = self.work.parent / file
            if file.endswith("01.json"):
                path.unlink()
            elif path.exists():
                raw = path.read_bytes()
                path.write_bytes(raw[:-1] + b"!" if path.name == "sample" else raw[:-4])
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            with self.assertRaises((ValueError, OSError)):
                self.open().run(2, self.sim)
            self.assertEqual(self.sim.calls, [1])

    def test_revocation_during_preparation(self):
        self.run_to(1)
        prepare = self.sim.prepare

        def revoke(*args):
            (self.work / "p01/run/stop").touch()
            return prepare(*args)
        self.sim.prepare = revoke
        with self.assertRaisesRegex(ValueError, "stop marker"):
            self.open().run(2, self.sim)
        self.assertEqual(self.sim.calls, [1])

    def test_revocation_of_current_position_before_dispatch(self):
        for fault in ("stop", "private/s2/stop", "space", "export"):
            with self.subTest(fault=fault):
                self.fresh()
                prepare = self.sim.prepare

                def revoke(directory, position):
                    profile = prepare(directory, position)
                    if fault == "space":
                        self.free.return_value = 80 << 20
                    elif fault == "export":
                        (self.export / "p01").mkdir()
                    else:
                        marker = directory / "run" / fault
                        marker.parent.mkdir(parents=True, exist_ok=True)
                        marker.touch()
                    return profile

                self.sim.prepare = revoke
                with self.assertRaisesRegex(ValueError, "stop marker|insufficient space|path changed"):
                    self.run_to(1)
                self.free.return_value = 80 << 30
                self.assertEqual(self.open().status()["phase"], "stopped")
                self.assertFalse(self.sim.calls)

    def test_changed_return_not_recoverable(self):
        self.crash("returned")
        (self.work / "p01/owner.jsonl").write_text("changed")
        with self.assertRaisesRegex(ValueError, "changed V2 return"):
            self.open().recover()
        self.verify.assert_not_called()

    def test_space_loss_before_issue_and_before_recovery(self):
        # V4.5 shared device: full work/export, both journals, one reserve.
        required = (20 * (512 + 192 + 2) + 64) << 20
        self.free.return_value = required - 1
        with self.assertRaisesRegex(ValueError, "insufficient space"):
            self.run_to(1)
        self.assertFalse(self.sim.calls)
        self.free.return_value += 1
        self.crash("returned")
        self.free.return_value = (66 << 20) - 1
        with self.assertRaisesRegex(ValueError, "journal"):
            self.open().recover()
        self.free.return_value += 1
        self.assertEqual(self.open().recover()["checked"], 1)
        with self.assertRaisesRegex(ValueError, "insufficient space"):
            self.open().run(2, self.sim)
        self.assertFalse(self.sim.calls)
