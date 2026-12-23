"""Verify both diagnostic overlays against the fixed §162 input and timer contract."""
import importlib.util
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

import analyze_timer
import install as timer


def sibling_startup():
    path = Path(__file__).resolve().parents[1] / "startup/install.py"
    spec = importlib.util.spec_from_file_location("startup_frozen", path)
    startup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(startup)
    return startup


STARTUP = sibling_startup()
ROOT = STARTUP.REPO
ARCHIVE = (ROOT or Path.cwd()) / "target/od7-pipeline-075/section-161/source-plain-04/source.tar.gz"


@unittest.skipUnless(ROOT and ARCHIVE.is_file(), "needs the archived §161 input")
class TimerPlacementTest(unittest.TestCase):
    def make_source(self, root):
        with tarfile.open(ARCHIVE) as archive:
            for name in STARTUP.INPUTS:
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_bytes(archive.extractfile(name).read())
        return STARTUP.install(root)

    def test_exact_input_and_both_gate_locations(self):
        stable = ROOT / "target/od7-pipeline-075/section-162/startup-dev"
        with tempfile.TemporaryDirectory(dir=stable) as temporary:
            for control in (False, True):
                source = Path(temporary) / str(control)
                self.make_source(source)
                receipt = timer.install(source, gate_after_first_poll=control)
                self.assertEqual(receipt["timer_period_ns"], 50_000_000)
                self.assertEqual(receipt["gate_placement"], "after_first_poll" if control else "before_timer")
                grid = (source / timer.GRID).read_text("utf8")
                reactor = grid[grid.index("fn spawn_grid_drive"):grid.index("fn spawn_admission_drive")]
                gate = reactor.index('election_gate("tick")')
                origin = reactor.index("let timer_origin")
                poll = reactor.index('event("timer_first_poll"')
                self.assertEqual(gate > poll > origin, control)
                self.assertEqual(gate < origin < poll, not control)
                fixture = (source / timer.FIXTURE).read_text("utf8")
                term_guard = fixture[fixture.index("if placement.leader.term != 1"):]
                self.assertLess(term_guard.index('retain_refused_ticks('), term_guard.index('return Err('))
                self.assertIn('"term", std::array::from_fn', term_guard)
                self.assertIn("interval_at(timer_origin, GRID_DRIVE_INTERVAL)", reactor)
                self.assertEqual(reactor.count('election_gate("tick")'), 1)
                self.assertEqual(grid.count('election_gate("campaign")'), 1)
                begin = grid.index("async fn drive_grid_once")
                calls = grid[begin:grid.index("async fn retry_local_voter_removal_for_drain", begin)]
                self.assertLess(calls.index("od7_local_startup::before_tick("), calls.index("handles.raft.tick"))
                self.assertLess(calls.index("handles.raft.tick"), calls.index("od7_local_startup::after_tick("))
                self.assertEqual(json.loads((source/timer.STAMP).read_bytes()), receipt)
                with self.assertRaisesRegex(ValueError, "fresh disposable"):
                    timer.install(source)

    def test_refuses_changed_frozen_input_before_writing(self):
        stable = ROOT / "target/od7-pipeline-075/section-162/startup-dev"
        with tempfile.TemporaryDirectory(dir=stable) as temporary:
            source = Path(temporary)
            self.make_source(source)
            (source / timer.TRACE).open("ab").close()
            path = source / timer.TRACE
            path.write_bytes(path.read_bytes()+b"\n")
            with self.assertRaisesRegex(ValueError, "differs from startup"):
                timer.install(source)
            self.assertFalse((source/timer.STAMP).exists())
            self.assertEqual(timer.sha((source/timer.GRID).read_bytes()), timer.PINS[timer.GRID])


class DeadlineTest(unittest.TestCase):
    def row(self, event, ns, **data):
        return {"event":event,"ns":ns,"data":data}

    def prefix(self, mode, release, begin, end, calls):
        row = self.row
        out = [
            row("timer_origin",end+2,before_ns=begin,after_ns=end,
                period_ns=50_000_000,gate_placement=mode),
            row("timer_first_poll",end+3),
            row("barrier_release",release,point="tick"),
            row("first_tick",calls[0]-1),
        ]
        for i, current in enumerate(calls):
            out += [row("tick_call",current,index=i,due_offset_ns=i*50_000_000),
                    row("tick_return",current+1,index=i,succeeded=True)]
        return sorted(out, key=lambda x:x["ns"])

    def test_failed_tick_after_release_is_not_hidden_by_zero_debt(self):
        rows = self.prefix("before_timer", 10, 20, 30, [100, 50_000_100])
        rows[-1]["data"]["succeeded"] = False
        result = analyze_timer.member(rows, "before_timer", True)
        self.assertEqual(result["failed_tick_indices"], [1])
        self.assertEqual(result["proved_debt"], [])

    def test_strict_timer_debt_excludes_immediate_first_tick(self):
        control = self.prefix("after_first_poll", 400_000_000, 10, 20,
                              [400_000_003, 400_000_005, 400_000_007])
        first = analyze_timer.member(control, "after_first_poll", True)
        self.assertEqual([x["index"] for x in first["proved_debt"]], [1,2])
        corrected = self.prefix("before_timer", 400_000_000, 400_000_010, 400_000_020,
                                [400_000_030,450_000_030,500_000_030])
        self.assertEqual(analyze_timer.member(corrected,"before_timer",True)["proved_debt"],[])

    def test_unknown_origin_bracket_has_no_strict_credit(self):
        late = self.prefix("after_first_poll", 50_000_015, 10, 20,
                           [50_000_021,50_000_025])
        result = analyze_timer.member(late,"after_first_poll",True)
        self.assertEqual(result["proved_debt"],[])
        self.assertEqual([x["index"] for x in result["uncertain_debt"]], [1])
        late.pop()
        self.assertEqual(analyze_timer.member(late,"after_first_poll",True)["uncertain_debt"],[])

    def test_premature_timer_in_corrected_profile_is_rejected(self):
        path = self.prefix("before_timer", 400_000_000, 10, 20, [400_000_030])
        with self.assertRaisesRegex(ValueError, "timer exists before listener gate release"):
            analyze_timer.member(path,"before_timer",True)


if __name__ == "__main__":
    unittest.main()
