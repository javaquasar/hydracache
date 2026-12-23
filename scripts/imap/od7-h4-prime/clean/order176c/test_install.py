"""Verify the shared execution includes against the pinned §176b source."""

from pathlib import Path
import sys
import unittest

import install

BASE = Path("target/od7-pipeline-075/section-176b/developer/install-03")
RUNNER = install.SUPPORT / "imap_od7_ax42.rs"


class Overlay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (BASE / RUNNER).read_bytes()

    def test_refactor_reconstructs_original_bytes(self):
        changed, segments = install.refactor(self.source)
        locations = [
            ("imap_od7_176c_run_receipt.rs", b"    let members =", b"    let ports ="),
            ("imap_od7_176c_stages.rs", b"    let stages =",
             b"    stages.and(after_placement).and(fixed_final).and(cleanup)"),
            ("imap_od7_176c_verdict.rs", b"    let attempted_blocks =",
             b"    seal(&cfg.evidence_dir).unwrap();"),
        ]
        for name, head, tail in locations:
            with self.subTest(fragment=name):
                original, inserted, invocation = segments[name]
                self.assertTrue(original.startswith(head))
                self.assertIn(tail, original if name != "imap_od7_176c_run_receipt.rs"
                              else self.source[self.source.index(original) + len(original):])
                self.assertEqual(changed.count(invocation), 1)
                self.assertEqual(inserted[2:-3], original)
                changed = changed.replace(invocation, inserted[2:-3])
        self.assertEqual(changed, self.source)

    def test_rejects_modified_measurement_code(self):
        needle = b"    async fn phase(&self, measure: Measure"
        data = self.source.replace(needle, needle + b" ", 1)
        with self.assertRaisesRegex(ValueError, "BlockExecutor::phase differs"):
            install.refactor(data)

    def test_rejects_modified_block_logic(self):
        needle = b"if selection.is_none() {\n                    checked?;"
        self.assertEqual(self.source.count(needle), 1)
        data = self.source.replace(needle, needle.replace(b"checked?;", b"let _ = checked;"))
        with self.assertRaisesRegex(ValueError, "execute region differs"):
            install.refactor(data)

    def test_rejects_opened_stand_gate(self):
        needle = 'assert!(selection.is_none(), "§176b stand execution is unissued");'.encode()
        self.assertEqual(self.source.count(needle), 1)
        data = self.source.replace(needle, b"assert!(true);")
        with self.assertRaisesRegex(ValueError, "stand gate changed"):
            install.refactor(data)

    def test_rejects_unpaired_or_ambiguous_region(self):
        for text in (b"nothing", b"end start", b"start start end", b"start end end"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                install.region(text, b"start", b"end")


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        BASE = Path(sys.argv.pop(1))
    unittest.main(verbosity=2)

