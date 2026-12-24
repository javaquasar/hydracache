"""Owner binding and fail-closed readback. The historical projection has no stop authority."""
import copy
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import rv7_p3 as fixed
import rv7_v2_export as export
import rv7_v3 as v3


def owner_for(profile, journal):
    return v3.Owner(run_id=profile["run_id"], registration_sha256=profile["registration_sha256"],
                    disposable_synthetic=True, journal=journal, comparison=profile)


class BindingTests(unittest.TestCase):
    def test_cli_delegates_to_the_same_module_as_fixed_prepare(self):
        import runpy
        with patch.object(v3, "main") as main:
            runpy.run_path(v3.__file__, run_name="__main__")
            main.assert_called_once_with()

    def test_owner_requires_exact_scout_or_series_issue_count(self):
        manifest = [(str(i), 1, "e" * 64) for i in range(46)]
        for scout, count in [(False, 30000), (True, 110000)]:
            for position in (1, 2):
                profile = fixed.registration(self.plan, position, scout=scout)
                journal = self.root / f"{scout}-{position}.jsonl"
                owner = owner_for(profile, journal)
                witness = owner._fixed_witness = object()
                receipt = dict(run_id=profile["run_id"], registration_sha256=profile["registration_sha256"],
                               member_pids=owner.member_pids, release_eligible=False, files=46,
                               manifest=manifest, manifest_sha256=export.manifest_digest(manifest),
                               issued=count, terminal=count, active=0, comparison=profile)
                with patch("rv7_supervisor.verify", return_value=receipt):
                    self.assertIs(owner._verified_export(self.root, self.root, witness), receipt)
                for bad in (count-1, count+1, 140000-count):
                    with patch("rv7_supervisor.verify", return_value=dict(receipt, issued=bad, terminal=bad)):
                        with self.assertRaisesRegex(ValueError, "unbound fixed"):
                            owner._verified_export(self.root, self.root, witness)
                with patch("rv7_supervisor.verify", return_value=dict(receipt, comparison=dict(profile, samples=0))):
                    with self.assertRaisesRegex(ValueError, "unbound fixed"):
                        owner._verified_export(self.root, self.root, witness)

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.plan = dict(run_id="1" * 32, registration_sha256="2" * 64,
                         measurement_binary_sha256="3" * 64, member_binary_sha256="4" * 64)
        self.profile = fixed.registration(self.plan, 3)
        self.owner = owner_for(self.profile, self.root / "owner.jsonl")

    def test_owner_is_independent_of_caller_and_public_mutations(self):
        pinned = copy.deepcopy(self.profile)
        self.profile["position"] = 4
        self.owner.comparison["rates"]["util_50"][0] += 1
        self.assertEqual(self.owner.comparison, pinned)
        public = self.root / "comparison.json"
        v3.write_new(public, pinned)
        self.owner.check_profile(self.root)
        public.write_text(json.dumps(self.profile))
        with self.assertRaisesRegex(ValueError, "comparison changed"):
            self.owner.check_profile(self.root)
        legacy = v3.Owner(run_id=pinned["run_id"], registration_sha256=pinned["registration_sha256"],
                          disposable_synthetic=True, journal=self.root / "legacy.jsonl")
        with self.assertRaisesRegex(ValueError, "V3 cannot admit"):
            legacy.check_profile(self.root)

    def test_invalid_profiles_before_start(self):
        for key, invalid in (("seed", 7), ("position", True), ("mode", "sequential"),
                             ("release_eligible", 0), ("samples", 10000.0), ("extra", None)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                owner_for(dict(self.profile, **{key: invalid}), self.root / "owner.jsonl")
        with self.assertRaisesRegex(ValueError, "disposable"):
            fixed.bind_position(self.root, self.profile, [], disposable_synthetic=False)

    def test_reject_unobserved_witness_before_readback(self):
        with patch("rv7_supervisor.verify") as verify:
            with self.assertRaisesRegex(ValueError, "missing fixed supervision"):
                self.owner._verified_export(self.root, self.root, object())
            verify.assert_not_called()

    def test_owner_raw_event_or_barrier_changes(self):
        path = self.root / "barriers.json"
        self.owner.preserve(path, [{"slot": 2}])
        self.owner.recheck_evidence()
        path.write_bytes(path.read_bytes().replace(b"2", b"1"))
        with self.assertRaisesRegex(ValueError, "owner evidence changed"):
            self.owner.recheck_evidence()

    def test_fixed_inventory_is_disjoint_from_ladder(self):
        paths = export.required_paths(fixed.LOADS, comparison=self.profile)
        self.assertIn("comparison.json", paths)
        self.assertEqual(len(paths), 46)
        self.assertFalse(any("saturation" in path for path in paths))
        for labels in (fixed.LOADS[:-1], fixed.LOADS[::-1], ("saturation-1",) + fixed.LOADS):
            with self.assertRaises(ValueError):
                export.required_paths(labels, comparison=self.profile)


@unittest.skipUnless(os.environ.get("OD7_P3_READBACK"), "optional local V3 archive")
class ExportTests(unittest.TestCase):
    def test_two_consistent_but_unregistered_trees_never_authorize(self):
        base = Path(os.environ["OD7_P3_READBACK"])
        with tempfile.TemporaryDirectory() as d:
            raw, dst = Path(d) / "raw", Path(d) / "copy"
            shutil.copytree(base / "export", raw, ignore=shutil.ignore_patterns("128-saturation*"))
            grid = v3.read(raw / "grid.json")
            pids = tuple(m["pid"] for m in grid["members"])
            identity = dict(run_id=grid["registration_id"], registration_sha256=grid["registration_sha256"])
            plan = dict(identity, member_binary_sha256=grid["build_sha256"],
                        measurement_binary_sha256=(raw / "build.txt").read_text().split()[0])
            profile = fixed.registration(plan, 3)
            stream = fixed.FixedStream(identity["run_id"], identity["registration_sha256"], pids, grid)
            with (base / "scout/events.jsonl").open("rb") as events:
                for event in map(json.loads, events):
                    if not event.get("phase", "").startswith("saturation-"):
                        stream.event(event)
            v3.write_new(raw / "comparison.json", profile)
            shutil.copytree(raw, dst)
            observed = stream.observation(raw, 4, export.RESERVE, 0, export.inventory(raw))

            def check(witness, comparison=profile):
                return export.verify(raw, dst, member_pids=pids, witness=witness,
                                     comparison=comparison, **identity)

            with self.assertRaisesRegex(ValueError, "unexpected phases"):
                check(observed, None)
            for mutation in (dict(active=1), dict(foreign_issues=1),
                             dict(reserve_min_bytes=export.RESERVE - 1)):
                with self.assertRaisesRegex(ValueError, "outstanding, foreign or reserve"):
                    check(replace(observed, **mutation))
            for folder in (raw, dst):
                (folder / "comparison.json").write_text(json.dumps(fixed.registration(plan, 1)))
            with self.assertRaisesRegex(ValueError, "profile mismatch"):
                check(replace(observed, manifest=export.inventory(raw)))
            for folder in (raw, dst):
                (folder / "comparison.json").write_text(json.dumps(profile))
                build = folder / "build.txt"
                build.write_text(build.read_text().replace(plan["measurement_binary_sha256"], "7" * 64))
            with self.assertRaisesRegex(ValueError, "unregistered build"):
                check(replace(observed, manifest=export.inventory(raw)))


if __name__ == "__main__":
    unittest.main()
