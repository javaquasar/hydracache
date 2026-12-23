"""Verify the frozen order176e installation and its gate placement."""

import json
from pathlib import Path
import sys
import unittest

import install

BASE = Path("target/od7-pipeline-075/section-176d/developer/install-02")
NEW = Path("target/od7-pipeline-075/section-176e/developer/install-01")
LOCK = Path("target/od7-pipeline-075/section-175c/source-s2-175c/source-lock.json")
RUNNER = install.SUPPORT / "imap_od7_ax42.rs"


def hashes(tree):
    return {f.relative_to(tree).as_posix(): install.sha(f.read_bytes())
            for f in tree.rglob("*") if f.is_file()}


class Overlay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = (BASE / RUNNER).read_bytes()
        cls.new = (NEW / RUNNER).read_bytes()
        cls.manifest = json.loads((NEW / "od7-order176e.json").read_bytes())
        cls.adapter = (NEW / install.SUPPORT / "imap_od7_176e_adapter.rs").read_text("utf8")

    def test_inventory_and_build_identity(self):
        old = hashes(BASE)
        new = hashes(NEW)
        original = {k: v["sha256"] for k, v in json.loads(LOCK.read_bytes())["files"].items()}
        manifest = self.manifest
        diff = manifest["changed_from_176d_sha256"]
        self.assertEqual(len(old), 1056)
        self.assertEqual(len(new), 1060)
        self.assertEqual(len(original), 1040)
        self.assertEqual(len(diff), 7)
        self.assertEqual(len(manifest["test_overlay_sha256"]), 20)
        self.assertEqual(new, old | diff | {"od7-order176e.json": new["od7-order176e.json"]})
        self.assertEqual(diff, {k: v for k, v in new.items()
                               if k != "od7-order176e.json" and old.get(k) != v})
        self.assertTrue(all(k.startswith("crates/hydracache-server/tests/") for k in diff))
        self.assertTrue(all(new[k] == v for k, v in original.items()
                            if not k.startswith("crates/hydracache-server/tests/")))
        recipe = manifest["overlay_recipe"]
        self.assertEqual(install.sha(json.dumps(recipe, sort_keys=True,
                                                separators=(",", ":")).encode()),
                         manifest["overlay_sha256"])
        self.assertEqual(old["od7-order176d.json"], manifest["parent_manifest_sha256"])
        self.assertTrue(all(new[k] == v for k, v in recipe["files"].items()))
        self.assertIs(manifest["execution_authorized"], False)
        self.assertIs(manifest["qualification"], False)

    def test_native_gate_and_preload_check_order(self):
        self.assertEqual(self.new, install.runner(self.base))
        self.assertEqual(install.region(self.new, install.PHASE), install.region(self.base, install.PHASE))
        gate = self.new.index(b"verify_issue(&cfg, &path, &raw_config, position)")
        prepare = self.new.index(b"prepare_issued(&cfg, permit)", gate)
        s2 = self.new.index(b"crate::od7_s2::stand::begin", prepare)
        self.assertLess(gate, prepare)
        self.assertLess(prepare, s2)
        plan = self.new.index(b"runtime S2 placement or full phase plans differ from registration")
        self.assertLess(plan, self.new.index(b"planned::preload(", plan))
        self.assertIn(b"run_mode(false, false).await",self.new)
        self.assertIn('assert!(selection.is_none(), "§176b stand execution is unissued");'.encode(),self.new)
        self.assertIn("run_mode(false, true).await",self.adapter)

    def test_offline_entry_exposes_no_runner_or_scheduler(self):
        dry, _ = self.adapter.split("#[tokio::test]", 1)
        dry = dry[dry.index("fn preflight("):]
        for forbidden in ("run_mode(", "Fixture::start", "planned::preload", "stand::begin",
                          'create_new(', "prepare_issued("):
            self.assertNotIn(forbidden,dry)
        self.assertIn('"issued":false',dry)
        self.assertIn('"get_count":0,"preload_operations":0',dry)
        self.assertIn("export_runtime(output",dry)

    def test_native_bound_reference_checks_digest_before_admission(self):
        text = (NEW / install.SUPPORT / "imap_od7_176e_admission.rs").read_text("utf8")
        self.assertLess(text.index("crate::sha256_hex"),text.index("Self::from_raw"))
        self.assertIn("expected_sha256",text)
        self.assertIn("enabled()?",text)
        self.assertEqual(text.count("File::open("),1)

    def test_rejects_missing_legacy_guard_in_source(self):
        anchor = 'assert!(selection.is_none(), "§176b stand execution is unissued");'.encode()
        raw = self.base.replace(anchor,b"assert!(true);")
        with self.assertRaisesRegex(ValueError,"source anchor"):
            install.runner(raw)


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        BASE, NEW, LOCK = map(Path, sys.argv[1:4])
        del sys.argv[1:4]
    unittest.main(verbosity=2)

