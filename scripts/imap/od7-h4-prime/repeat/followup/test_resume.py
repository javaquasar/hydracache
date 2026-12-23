"""Verify the bounded resume and its A/A dependency offline."""

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import aa
import resume


WORK = resume.seq.WORK / "resume-dev"


def roster():
    schedule = resume.seq.schedule("pair", (resume.B, resume.D))
    profiles = {}
    rows = {}
    for item in schedule:
        profile = item["profile"]
        scope = resume.ORIGINAL + "-" + profile[0]
        record = resume.seq.attempt(item, scope, "pair", "1"*64)
        rows[item["slot"]] = (None, 0, WORK / scope, dict(record, reference_sha256="2"*64))
        profiles[profile] = dict(profile=profile, label="test", scope=scope, budget={"preserved": True},
                                 scratch=1024, phase="observation")
    return dict(schedule=schedule, profiles=profiles, scope=resume.ORIGINAL, step="pair"), rows


class PlanTests(unittest.TestCase):
    def test_only_scope_and_slot_change_for_exactly_original_6_and_7(self):
        plan, handles = roster()
        profiles, rows = resume.revised_specs(plan, handles)
        self.assertEqual([(r["logical_slot"], r["local_slot"], r["profile_index"]) for r in rows],
                         [(6, 0, 0), (7, 1, 0)])
        self.assertEqual([r["profile"] for r in rows], ["instrumented", "plain"])
        for row in rows:
            native, = profiles[row["profile"]]["attempts"]
            initial = handles[row["logical_slot"]][3]
            self.assertEqual(native, dict({k: v for k, v in initial.items() if k != "reference_sha256"},
                                          slot=row["local_slot"], scope=row["scope"]))
            self.assertEqual(profiles[row["profile"]]["budget"], plan["profiles"][row["profile"]]["budget"])

    def test_original_positions_3_to_7_cannot_have_a_directory(self):
        with tempfile.TemporaryDirectory(dir=WORK) as tmp:
            work = Path(tmp)
            plan, handle = roster()
            for slot, (active, index, home, spec) in list(handle.items()):
                home = work / home.name
                handle[slot] = (active, index, home, spec)
                (home / "attempts").mkdir(parents=True, exist_ok=True)
                if slot < 3:
                    (home / "attempts" / spec["attempt_id"]).mkdir()
            resume.matched_prefix(plan, handle)
            _, _, home, spec = handle[4]
            (home / "attempts" / spec["attempt_id"]).mkdir()
            with self.assertRaisesRegex(ValueError, "original unissued position"):
                resume.matched_prefix(plan, handle)

    def test_registered_key_order_and_plan_are_byte_pinned(self):
        with tempfile.TemporaryDirectory(dir=WORK) as tmp:
            work = Path(tmp)
            old, handles = roster()
            profiles, rows = resume.revised_specs(old, handles)
            plan = dict(profiles=profiles, schedule=rows)
            mocks = {}
            for row in rows:
                current = work / row["scope"]
                historical = work / row["historical_scope"]
                name = row["attempt_id"] + ".json"
                for base in (current, historical):
                    (base / "references").mkdir(parents=True)
                    (base / "references" / name).write_bytes(b"test exact plan bytes")
                row["reference_sha256"] = resume.sha(current / "references" / name)
                profile = profiles[row["profile"]]
                resume.save(current / "registration.json", {"test": current.name})
                build_path = work / ("transfer-" + profile["label"]) / "data"
                build_path.mkdir(parents=True, exist_ok=True)
                build = {"test": "release"}
                if not (build_path / "build-receipt.json").exists():
                    resume.save(build_path / "build-receipt.json", build)
                native, = profile["attempts"]
                reg = dict(budget=profile["budget"], attempts=[dict(native, reference_sha256=row["reference_sha256"])])
                result = (current, {"build": build, "phase": "observation"}, reg,
                          {"registration_sha256": resume.sha(current / "registration.json")})
                mocks[row["profile"]] = type("CheckedLauncher", (), {"checked_plan": lambda *_args, r=result: r})()
            with patch.object(resume, "launcher", side_effect=lambda _plan, profile: mocks[profile]):
                self.assertEqual(len(resume.checked_profiles(work, plan)), 2)
                changed = rows[0]
                (work / changed["scope"] / "references" / (changed["attempt_id"] + ".json")).write_bytes(b"key changed")
                with self.assertRaisesRegex(ValueError, "key, plan digest or order"):
                    resume.checked_profiles(work, plan)


class FakeLaunch:
    def __init__(self, path, spec, log, *, technical=False, overlapping=False):
        self.home, self.spec, self.log = path, spec, log
        self.registered_slot = None
        self.technical, self.overlapping = technical, overlapping

    def launch(self, work, scope, start, stop):
        assert self.home.name == scope and self.registered_slot == start == stop == 0
        self.log.append(self.spec["slot"])
        folder = self.home / "attempts" / self.spec["attempt_id"]
        folder.mkdir()
        t = 0 if self.overlapping else 5 + self.spec["slot"]
        resume.save(folder / "attempt-receipt.json",
                    dict(started_utc=f"2026-12-17T00:00:{t:02}+00:00",
                         finished_utc=f"2026-12-17T00:00:{t:02}+00:00"))
        resume.save(folder / "passport.json", dict(attempt=self.spec, seal_sha256=resume.sha(self.home / "seal.json")))
        if self.technical:
            raise OSError("synthetic capture failure")
        return 0


class SequenceTests(unittest.TestCase):
    def fake_run(self, *, reject=False, technical=False, overlapping=False, drift=False):
        with tempfile.TemporaryDirectory(dir=WORK) as tmp:
            work = Path(tmp).resolve()
            out = work / resume.MIRROR
            out.mkdir()
            resume.save(out / "registered.json", {"seal": "test clock"})
            old, source = roster()
            profiles, schedule = resume.revised_specs(old, source)
            issued, handles = [], []
            for row in schedule:
                home = work / row["scope"]
                (home / "attempts").mkdir(parents=True)
                resume.save(home / "registration.json", {"test": home.name})
                resume.save(home / "seal.json", {"test": home.name})
                spec, = profiles[row["profile"]]["attempts"]
                handles.append((FakeLaunch(home, spec, issued, technical=technical and spec["slot"] == 0,
                                           overlapping=overlapping and spec["slot"] == 0), home, spec))
            clock = dict(started_utc="2026-12-17T00:00:02+00:00", finished_utc="2026-12-17T00:00:02+00:00")
            stop = dict(slot=2, physical_scope="rpair-01-p", registration_sha256="0"*64,
                        unissued=[dict(slot=slot, cell=resume.D, attempt_id=f"held-{slot}",
                                       profile="plain", replicate=1) for slot in (3, 4, 5)])
            plan = dict(profiles=profiles, schedule=schedule, elapsed={},
                        original_rows=[dict(slot=0, profile="plain"), dict(slot=1, profile="instrumented")],
                        placement_stop=stop, original_stop_clock=clock, original_forward_clock=clock,
                        original_comparison={"positions": [0, 1]})

            def extract(folder, spec):
                live = resume.read(folder / "attempt-receipt.json")
                status = "not_admitted" if reject and spec["slot"] == 0 else "verified"
                return dict(live, status="verified"), dict(slot=spec["slot"], status=status, attempt=spec["attempt_id"])

            expected_reverse = dict(positions=[6, 7], arms={"A": {"passed": not drift}, "B": {"passed": True}})
            with patch.object(resume.seq, "extract", side_effect=extract), \
                    patch.object(resume.seq, "bind_attempt", return_value={"proof": True}), \
                    patch.object(resume, "unchanged"), patch.object(resume, "contrast", return_value=expected_reverse):
                result = resume.evaluate(work, out, plan, handles, issue=True)
                self.assertEqual(result, resume.evaluate(work, out, plan, handles))
                return issued, result

    def test_successful_mirror_preserves_historical_outcome_and_time_gap(self):
        issued, result = self.fake_run()
        self.assertEqual(issued, [0, 1])
        self.assertEqual(result["eligible"], [resume.B])
        self.assertEqual([r["positions"] for r in result["comparisons"]], [[0, 1], [6, 7]])
        self.assertEqual(result["elapsed"]["between_forward_and_reverse_us"], 3_000_000)
        self.assertEqual(result["elapsed"]["mirror_between_processes_us"], 1_000_000)
        self.assertIn(resume.D, result["blocked"])

    def test_failed_i_positive_control_keeps_p_unissued(self):
        issued, result = self.fake_run(reject=True)
        self.assertEqual(issued, [0])
        self.assertEqual([result["rows"][i]["status"] for i in (6, 7)], ["not_admitted", "unissued"])
        self.assertEqual(result["eligible"], [])

    def test_technical_or_overlapping_i_preserves_receipt_and_blocks_p(self):
        for config in ({"technical": True}, {"overlapping": True}):
            issued, result = self.fake_run(**config)
            self.assertEqual(issued, [0])
            self.assertEqual(result["technical_stop"]["slot"], 6)
            self.assertIn("attempt-receipt.json", result["technical_stop"]["preserved"])
            self.assertEqual(result["rows"][7]["status"], "unissued")

    def test_reverse_profile_drift_blocks_aa_after_both_measurements(self):
        issued, result = self.fake_run(drift=True)
        self.assertEqual(issued, [0, 1])
        self.assertEqual(result["blocked"][resume.B], "reverse_profile_effect")
        self.assertEqual(result["eligible"], [])

    def test_aa_requires_exact_registered_lineage_for_b_linux(self):
        scopes = ("rpair-01-p", "rpair-01-i", "rmirror-01-i", "rmirror-01-p")
        rows = [dict(cell=resume.B, replicate=1 if i < 2 else 2, profile="plain" if i in (0, 3) else "instrumented",
                     status="verified", slot=slot, attempt=f"attempt-{slot}", scope=scope,
                     seal_sha256="a"*64, analysis_sha256="b"*64, archive_sha256="c"*64,
                     registration_sha256=str(i)*64) for i, (scope, slot) in enumerate(zip(scopes, [0, 1, 6, 7]))]
        report = dict(scope=resume.MIRROR, step="pair", complete=True, rows=rows, blocked={}, eligible=[resume.B],
                      qualification=False, comparisons=[
                          dict(cell=resume.B, replicate=i+1, positions=slots, arms={"A": {"passed": True}, "B": {"passed": True}})
                          for i, slots in enumerate(([0, 1], [6, 7]))])
        self.assertEqual([r["scope"] for r in aa.decisions_from_pair(report)[resume.B]["admission"]], list(scopes))
        for field in ("scope", "registration_sha256"):
            mutated = deepcopy(report)
            mutated["rows"][3][field] = mutated["rows"][0][field]
            with self.assertRaisesRegex(ValueError, "original and mirror registrations"):
                aa.decisions_from_pair(mutated)


if __name__ == "__main__":
    WORK.mkdir(exist_ok=True)
    unittest.main()
