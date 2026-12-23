"""Verify the disposable fixture transformation against the archived buffer03 source."""
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

import install_rate


REPO = Path(__file__).resolve().parents[6]
EVIDENCE = REPO / "target/od7-pipeline-075"
OVERLAY = EVIDENCE / "section-164/buffer03-overlay.tar.gz"
PATCHED = "e7681b1859dee2e248254efb5c5acf43beffffb79119cdcc1b4b19a409a617b0"


class Installation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tarfile.open(OVERLAY, "r:gz") as archive:
            cls.original = archive.extractfile("src/" + install_rate.FIXTURE.as_posix()).read()

    def setUp(self):
        staging = EVIDENCE / "section-164/install-dev"
        staging.mkdir(exist_ok=True)
        manager = tempfile.TemporaryDirectory(dir=staging)
        self.addCleanup(manager.cleanup)
        self.root = Path(manager.name)
        self.src = self.root / "src"
        self.path = self.src / install_rate.FIXTURE
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(self.original)

    def test_exact_overlay_and_receipt(self):
        receipt = self.root / "receipt.json"
        note = install_rate.install(self.src, receipt)
        self.assertEqual(json.loads(receipt.read_bytes()), note)
        self.assertEqual(note["input_sha256"], install_rate.INPUT_SHA256)
        self.assertEqual(note["output_sha256"], PATCHED)
        self.assertEqual(note["output_sha256"], install_rate.digest(self.path.read_bytes()))
        self.assertEqual(note["rate_percent"], [100, 50])
        self.assertEqual(note["stable_term_before_preload"], 1)
        self.assertEqual(sorted(p for p in self.src.rglob("*") if p.is_file()), [self.path])

    def test_refuses_unpinned_input_and_leaves_existing_bytes(self):
        altered = self.original.replace(b"1_745.185_762_579_507", b"1_745.0")
        self.assertNotEqual(altered, self.original)
        self.path.write_bytes(altered)
        with self.assertRaisesRegex(ValueError, "input file differs"):
            install_rate.install(self.src)
        self.assertEqual(self.path.read_bytes(), altered)

    def test_refuses_repository_and_repeated_installations(self):
        (self.src / ".git").write_text("gitdir: other", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "disposable source copy"):
            install_rate.install(self.src)
        (self.src / ".git").unlink()
        install_rate.install(self.src)
        with self.assertRaisesRegex(ValueError, "input file differs"):
            install_rate.install(self.src)
        self.assertEqual(install_rate.digest(self.path.read_bytes()), PATCHED)

    def test_refuses_overwriting_a_receipt_before_installing(self):
        receipt = self.root / "receipt.json"
        receipt.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            install_rate.install(self.src, receipt)
        self.assertEqual(receipt.read_bytes(), b"keep")
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_runtime_uses_the_same_rate_for_hash_timer_and_receipt(self):
        fixture = install_rate.transform(self.original.decode("utf8"))
        self.assertEqual(fixture.count("let rate = cfg.registered_rate()"), 2)
        for expected in (
            "then_some(rate)",
            "Mode::Paced { rate: self.rate }",
            "timer.begin(clock, count, self.rate)",
            "AbsolutePacer::start_on(clock, count, self.rate, pacer_cpu)",
            '"payload_bytes":PAYLOAD_BYTES,"rate":rate',
        ):
            with self.subTest(expected=expected):
                self.assertEqual(fixture.count(expected), 1)
        self.assertIn('Some("100") => Ok(RATE)', fixture)
        self.assertIn('Some("50") => Ok(RATE / 2.0)', fixture)
        self.assertLess(fixture.index('admission.check("stable"'), fixture.index('stable.leader.term != 1'))
        self.assertLess(fixture.index('stable.leader.term != 1'), fixture.index("planned::preload"))
        self.assertIn(install_rate.STABLE_TERM_REFUSAL, fixture)


if __name__ == "__main__":
    unittest.main()
