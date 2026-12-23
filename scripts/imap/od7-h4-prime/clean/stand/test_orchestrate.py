"""Local controls for §175 chronology, phase gates and fail-closed history."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from stand import orchestrate as o

ctl = o.ctl
NOW = datetime(2026, 12, 17, tzinfo=timezone.utc)
TESTER = o.HERE.parents[4] / "target/od7-pipeline-075/section-175/tester"


def pin(x):
    return ctl.digest(str(x))


def windows(seconds, index, stop_ns=50_000_000, cell="b-linux-off"):
    start = NOW + timedelta(seconds=index * 30)
    stop = start + timedelta(seconds=seconds)
    return dict(started=start.isoformat(), finished=stop.isoformat(), identities=[
        [500 + index * 10 + k, 1000 + k] for k in range(4)],
        summary=dict(archive_sha256=pin(index), cell=cell, status="verified",
                     peak=dict(cell=cell, raw=1 << 20, temp=2 << 20, persistent=1 << 20,
                               free=4 << 30, mem=4 << 30)),
        independent=dict(archive_sha256=pin(index), pace=[dict(drain_ns=stop_ns)]))


class Checks(unittest.TestCase):
    def test_chronology_exact_boundary(self):
        first, second = windows(30, 0), windows(4, 1)
        o.check_history([first, second])
        with self.assertRaisesRegex(ValueError, "overlapping"):
            o.check_history([second, first])
        first["finished"] = (NOW + timedelta(seconds=30, microseconds=1)).isoformat()
        with self.assertRaisesRegex(ValueError, "overlapping"):
            o.check_history([first, second])
        first["finished"] = first["started"]
        with self.assertRaisesRegex(ValueError, "overlapping"):
            o.check_history([first])

    def test_duplicate_archive_and_process(self):
        first, second = windows(5, 0), windows(5, 1)
        second["summary"]["archive_sha256"] = first["summary"]["archive_sha256"]
        with self.assertRaisesRegex(ValueError, "reused"):
            o.check_history([first, second])
        second["summary"]["archive_sha256"] = pin(95)
        second["identities"][3] = first["identities"][3]
        with self.assertRaisesRegex(ValueError, "reused"):
            o.check_history([first, second])
        first["identities"][2] = first["identities"][3]
        with self.assertRaisesRegex(ValueError, "reused"):
            o.check_history([first])

    def test_four_short_controls_and_forecasts(self):
        cells = ("b-linux-off", "e-linux-off", "b-c1-off", "e-c1-off")
        a = dict(protocol_sha256=pin("proto"), build_receipt_sha256=pin("build"))
        good = [windows(10, i, cell=cell) for i, cell in enumerate(cells)]
        good[2] = windows(18.75, 2, stop_ns=937_500_000, cell=cells[2])
        result = o.forecast(good, a)
        self.assertEqual(len(result["controls"]), 4)
        self.assertEqual(result["timing"][2]["projected_seconds"], 600)
        self.assertEqual(result["timing"][2]["projected_drain_ns"], 30_000_000_000)
        with self.assertRaisesRegex(ValueError, "four short"):
            o.forecast(good[:3], a)
        good[2] = windows(18.750001, 2, cell=cells[2])
        with self.assertRaisesRegex(ValueError, "timing forecast"):
            o.forecast(good, a)
        good[2] = windows(5, 2, stop_ns=937_500_001, cell=cells[2])
        with self.assertRaisesRegex(ValueError, "timing forecast"):
            o.forecast(good, a)
        good[2] = windows(5, 2, cell=cells[2])
        good[2]["summary"]["peak"]["free"] = 100
        with self.assertRaisesRegex(ValueError, "persistent reserve"):
            o.forecast(good, a)


class History(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        temp = self.stack.enter_context(tempfile.TemporaryDirectory(dir=TESTER, prefix="orchestrate-"))
        self.work = Path(temp)
        self.plan = ctl.make_plan(o.SCOPE, pin("proto"), pin("build"), {"source": pin("source")}, pin("cal"))
        self.auth = dict(protocol_sha256=pin("proto"), build_receipt_sha256=pin("build"))
        self.rows = {o.CAL: [dict(attempt_id=f"short-{i}") for i in range(4)],
                     o.AA: self.plan["slots"][:16], o.BE: self.plan["slots"][16:]}
        self.extractions = {}
        self.stack.enter_context(patch.object(o, "token", return_value=self.auth))
        self.stack.enter_context(patch.object(o, "options", return_value=(self.plan, {}, 1, {})))
        self.stack.enter_context(patch.object(o.sequence, "extract", side_effect=lambda f, s: self.extractions[f]))
        self.stack.enter_context(patch.object(o.driver, "make_runner", side_effect=self.runner))
        self.prepare = self.stack.enter_context(patch.object(o.driver, "prepare", side_effect=AssertionError))
        self.run = self.stack.enter_context(patch.object(o.driver, "run_one", side_effect=AssertionError))
        ctl._write(self.work/"authority.json", self.auth)

    def tearDown(self):
        self.prepare.assert_not_called()
        self.run.assert_not_called()

    def runner(self, plan, phase, *_a, **_kw):
        return Mock(checked_plan=Mock(return_value=(None, None, {"attempts": self.rows[phase]}, None)))

    def location(self, phase):
        return self.work / o.bridge.phase_scope(o.SCOPE, phase)

    def registered(self, phase):
        out = self.location(phase)
        (out/"attempts").mkdir(parents=True)
        for label in ("seal", "launcher-check"):
            ctl._write(out/(label+".json"), {"mock": label})
        name = "calibration-plan.json" if phase == o.CAL else "full-plan.json"
        if not (self.work/name).exists():
            ctl._write(self.work/name, self.plan)
        ctl._write(self.work/(phase+"-boundary.json"),
                   dict(seal=ctl.file_sha(out/"seal.json"), launcher=ctl.file_sha(out/"launcher-check.json"),
                        token=ctl.file_sha(self.work/"authority.json"), plan=ctl.file_sha(self.work/name)))
        return out

    def complete(self, phase, index, serial, *, miss=False):
        spec = self.rows[phase][index]
        f = self.location(phase)/"attempts"/spec["attempt_id"]
        f.mkdir()
        ctl._write(f/"repeat-seal.json", {"test": serial})
        row = windows(5, serial)
        if phase != o.CAL:
            ranks = {arm: {pop: dict.fromkeys(ctl.CLOCKS, 100 if arm == "A" or not miss else 106)
                           for pop in ctl.POPS} for arm in ctl.ARMS}
            rare = None if spec["mode"] == "linux" else {arm: dict(sdk_n=65536, sdk_ge_25_ms=0,
                     sdk_ge_40_ms=0, sdk_p9999_ns=100 if arm == "A" or not miss else 106) for arm in ctl.ARMS}
            receipt = ctl.record(self.plan, spec["slot"], row["summary"]["archive_sha256"], ranks,
                                 rare=rare, origin="archive")
            row["primary"] = receipt
            row["independent"]["record_sha256"] = ctl.digest(receipt)
        row["seal"] = ctl.file_sha(f/"repeat-seal.json")
        self.extractions[f] = (dict(started_utc=row["started"], finished_utc=row["finished"],
                                   process_identities=row["identities"],
                                   status="not_admitted" if miss else "verified"), row["summary"])
        ctl._write(f/"crosscheck.json", row)
        ctl._write(f/"witness.json", dict(sha256=ctl.file_sha(f/"crosscheck.json")))
        return row

    def calibration(self):
        self.registered(o.CAL)
        rows = [self.complete(o.CAL, i, i) for i in range(4)]
        self.assertEqual(o.history(self.work, self.auth)[:2], (o.AA, None))
        ctl._write(self.work/"calibration.json", o.forecast(rows, self.auth))

    def test_future_and_unclosed_directories(self):
        out = self.registered(o.CAL)
        self.assertEqual(o.history(self.work, self.auth)[:2], (o.CAL, 0))
        late = out/"attempts"/"short-2"
        late.mkdir()
        with self.assertRaisesRegex(ValueError, "unexpected attempts"):
            o.history(self.work, self.auth)
        late.rmdir()
        incomplete = out/"attempts"/"short-0"
        incomplete.mkdir()
        with self.assertRaisesRegex(ValueError, "failed or incomplete"):
            o.history(self.work, self.auth)
        incomplete.rmdir()
        self.registered(o.AA)
        with self.assertRaisesRegex(ValueError, "phase issued early"):
            o.history(self.work, self.auth)

    def test_cli_rejects_late_phase(self):
        self.registered(o.CAL)
        with self.assertRaisesRegex(ValueError, "registration not due"):
            o.main(self.work, "register-be")
        with self.assertRaisesRegex(ValueError, "phase not admitted"):
            o.main(self.work, "run-aa")

    def test_still_waiting_at_three_of_four(self):
        self.calibration()
        self.registered(o.AA)
        for i in range(15):
            self.complete(o.AA, i, 4+i)
        phase, index, _, status = o.history(self.work, self.auth)
        self.assertEqual((phase, index), (o.AA, 15))
        self.assertIn(3, [value["passed"] for value in status["aa"].values()])
        self.registered(o.BE)
        with self.assertRaisesRegex(ValueError, "phase issued early"):
            o.history(self.work, self.auth)

    def test_fail_in_one_mode_and_eligible_next_slot(self):
        self.calibration()
        self.registered(o.AA)
        # B/Linux fails its first pair. The other three cells each pass all four pairs.
        withheld = {r["slot"] for r in self.rows[o.AA] if
                    r["policy"] == "B" and r["mode"] == "linux" and r["slot"] != 0}
        for i in range(16):
            if i not in withheld:
                self.complete(o.AA, i, 4+i, miss=i == 0)
        self.assertEqual(o.history(self.work, self.auth)[:2], (o.BE, None))
        out = self.registered(o.BE)
        phase, index, _, status = o.history(self.work, self.auth)
        self.assertEqual((phase, index, status["next_offline_slot"]), (o.BE, 4, 20))
        wrong = out/"attempts"/self.rows[o.BE][7]["attempt_id"]
        wrong.mkdir()
        with self.assertRaisesRegex(ValueError, "unexpected attempts"):
            o.history(self.work, self.auth)

    def test_all_four_pairs_open_first_comparison_slot(self):
        self.calibration()
        self.registered(o.AA)
        for i in range(16):
            self.complete(o.AA, i, 4+i)
        self.assertEqual(o.history(self.work, self.auth)[:2], (o.BE, None))
        self.registered(o.BE)
        phase, index, _, status = o.history(self.work, self.auth)
        self.assertEqual((phase, index, status["next_offline_slot"]), (o.BE, 0, 16))
        self.assertEqual([x["passed"] for x in status["aa"].values()], [4]*4)


if __name__ == "__main__":
    unittest.main()