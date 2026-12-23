"""Verify the §176d test-only installation against both frozen inputs."""

import json
import re
from pathlib import Path
import sys
import unittest

import install

BASE = Path("target/od7-pipeline-075/section-176c/developer/install-01")
NEW = Path("target/od7-pipeline-075/section-176d/developer/install-02")
LOCK = Path("target/od7-pipeline-075/section-175c/source-s2-175c/source-lock.json")


def hashes(tree):
    return {f.relative_to(tree).as_posix(): install.digest(f.read_bytes())
            for f in tree.rglob("*") if f.is_file()}


class Overlay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = (BASE / install.SUPPORT / "imap_od7_ax42.rs").read_bytes()
        cls.new = (NEW / install.SUPPORT / "imap_od7_ax42.rs").read_bytes()
        cls.manifest = json.loads((NEW / "od7-order176d.json").read_bytes())

    def test_pinned_input_and_exclusive_scope(self):
        previous = hashes(BASE)
        current = hashes(NEW)
        original = {k: v["sha256"] for k, v in json.loads(LOCK.read_bytes())["files"].items()}
        changed = self.manifest["changed_from_176c_sha256"]
        self.assertEqual(len(current), 1056)
        self.assertEqual(len(previous), 1052)
        self.assertEqual(len(original), 1040)
        self.assertEqual(install.digest((BASE / "od7-order176c.json").read_bytes()),
                         self.manifest["parent_manifest_sha256"])
        self.assertEqual(
            previous | changed | {"od7-order176d.json": current["od7-order176d.json"]}, current,
        )
        self.assertEqual(
            {k: current[k] for k in changed},
            {k: v for k, v in current.items() if k != "od7-order176d.json" and previous.get(k) != v},
        )
        source_files = {k: v for k, v in original.items() if not k.startswith(
            "crates/hydracache-server/tests/")}
        self.assertEqual({k: current[k] for k in source_files}, source_files)
        self.assertTrue(all(k.startswith("crates/hydracache-server/tests/") for k in changed))
        self.assertEqual(len(changed), 10)
        self.assertEqual(len(self.manifest["test_overlay_sha256"]), 17)
        self.assertIs(self.manifest["qualification"], False)
        self.assertIs(self.manifest["execution_authorized"], False)

    def test_real_native_boundary_shared_and_phase_unchanged(self):
        produced, helper = install.native_entry(self.base)
        self.assertEqual(produced, self.new)
        self.assertEqual(self.new.count(b"fixed_owners::Admission::from_env(output, &blocks)?"), 1)
        self.assertIn(b"*stamp = fixed.as_ref().map(fixed_owners::Admission::stamp);", helper)
        self.assertEqual(install.digest(helper), self.manifest["admission"]["helper_sha256"])
        self.assertEqual(install.region(self.new, install.PHASE), install.region(self.base, install.PHASE))
        self.assertEqual(install.region(self.new, install.EXECUTE),
                         install.region(self.base, install.EXECUTE))
        self.assertEqual(self.new.count(install.STAND_GUARD), 1)
        model = (NEW / install.SUPPORT / "imap_od7_176d_native_cycle.rs").read_bytes()
        self.assertEqual(model.count(b"load_fixed_admission(&cfg, &mut stamp)"), 1)
        self.assertNotIn(b"scripted-local-input", model)
        self.assertIsNone(re.search(rb"(?<!-> )\bStamp\s*\{", model))
        self.assertIn(b"receipt_stamp.reference_sha256 != expected_ref", model)
        for name in (b"run_receipt", b"stages", b"verdict"):
            self.assertIn(b'include!("imap_od7_176c_' + name + b'.rs")', model)

    def test_no_logic_drift_in_included_cycle(self):
        for name, old, new in (("run_receipt", b"&run)?;", b"&decorate_cycle_receipt(run))?;"),
                               ("stages", b"&block)?;", b"&decorate_cycle_receipt(block))?;"),
                               ("verdict", b"&verdict).unwrap();",
                                b"&decorate_cycle_receipt(verdict)).unwrap();")):
            with self.subTest(name=name):
                f = install.SUPPORT / f"imap_od7_176c_{name}.rs"
                original, result = (p.joinpath(f).read_bytes() for p in (BASE, NEW))
                self.assertEqual(install.replace_once(result, new, old), original)

    def test_rejects_removed_gate(self):
        changed = self.base.replace(install.STAND_GUARD, b"assert!(true);")
        with self.assertRaisesRegex(ValueError, "stand gate"):
            install.native_entry(changed)

    def test_rejects_changed_native_admission(self):
        changed = self.base.replace(b"fixed_owners::Admission::from_env(output, &blocks)?",
                                    b"None", 1)
        with self.assertRaisesRegex(ValueError, "source anchor"):
            install.native_entry(changed)


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        BASE, NEW, LOCK = map(Path, sys.argv[1:4])
        del sys.argv[1:4]
    unittest.main(verbosity=2)

