"""Verify the installer against both archived §161 and §164 source inputs."""

import json
from pathlib import Path
import tarfile
import tempfile
import unittest

import install_connections as installer


ROOT = Path(__file__).resolve().parents[6]
EVIDENCE = ROOT / "target/od7-pipeline-075"
BASE = EVIDENCE / "section-161/source-plain-04/source.tar.gz"
PREVIOUS = EVIDENCE / "section-164/rate01-overlay.tar.gz"
STAGING = EVIDENCE / "section-165/install-dev"


class ArchiveInputs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        wanted = [(installer.SUPPORT / n).as_posix() for n in installer.INPUT_SHA256]
        with tarfile.open(BASE) as body:
            cls.inputs = {name: body.extractfile(name).read() for name in wanted}
        with tarfile.open(PREVIOUS) as body:
            changed = (installer.SUPPORT / installer.FIXTURE).as_posix()
            cls.inputs[changed] = body.extractfile("src/" + changed).read()
        STAGING.mkdir(parents=True, exist_ok=True)

    def setUp(self):
        scope = tempfile.TemporaryDirectory(dir=STAGING)
        self.addCleanup(scope.cleanup)
        self.path = Path(scope.name)
        self.source = self.path / "src"
        self.support = self.source / installer.SUPPORT
        self.support.mkdir(parents=True)
        for name, body in self.inputs.items():
            (self.source / name).write_bytes(body)

    def assert_pristine(self):
        self.assertFalse((self.support / installer.SOCKETS).exists())
        self.assertEqual(self.inputs, {name: (self.source / name).read_bytes() for name in self.inputs})

    def test_exact_archives_install_with_reproducible_receipt(self):
        output = self.path / "install.json"
        note = installer.install(self.source, output)
        self.assertEqual(note, json.loads(output.read_bytes()))
        self.assertEqual(note["connections_variable"], "HC_OD7_CONNECTIONS_PER_SLOT")
        self.assertEqual(note["connections_per_slot"], [1, 2])
        self.assertEqual(note["rate_percent"], 100)
        self.assertEqual(len(note["files"]), 6)
        for name, pins in note["files"].items():
            actual = (self.source / name).read_bytes()
            self.assertEqual(pins["output_sha256"], installer.digest(actual))
            old = self.inputs.get(name)
            self.assertEqual(pins["input_sha256"], installer.digest(old) if old else None)
        with self.assertRaisesRegex(ValueError, "differs from verified"):
            installer.install(self.source)

    def test_mismatch_refuses_all_edits(self):
        bad = installer.PLANNED
        payload = self.support / bad
        payload.write_bytes(b"other fixture")
        with self.assertRaisesRegex(ValueError, bad):
            installer.install(self.source)
        self.assertFalse((self.support / installer.SOCKETS).exists())
        for name, body in self.inputs.items():
            if not name.endswith(bad):
                self.assertEqual((self.source / name).read_bytes(), body)

    def test_existing_receipt_refuses_all_edits(self):
        output = self.path / "install.json"
        output.write_bytes(b"known")
        with self.assertRaises(FileExistsError):
            installer.install(self.source, output)
        self.assertEqual(output.read_bytes(), b"known")
        self.assert_pristine()

    def test_existing_module_refuses_to_replace_it(self):
        output = self.support / installer.SOCKETS
        output.write_bytes(b"known")
        with self.assertRaises(FileExistsError):
            installer.install(self.source)
        self.assertEqual(output.read_bytes(), b"known")
        for name, body in self.inputs.items():
            self.assertEqual((self.source / name).read_bytes(), body)

    def test_checkout_refuses_all_edits(self):
        (self.source / ".git").write_text("gitdir: ../outside\n", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "disposable source copy"):
            installer.install(self.source)
        self.assert_pristine()

    def test_capture_is_outside_timed_phase_and_keeps_drained_rows(self):
        installer.install(self.source)
        fixture = (self.support / installer.FIXTURE).read_text(encoding="utf8")
        self.assertLess(fixture.index("let sockets_before"), fixture.index("let prepared"))
        self.assertLess(fixture.index("let timer = timer.map(AbsolutePacer::finish)"), fixture.index("let session_issue"))
        self.assertLess(fixture.index("let session_issue"), fixture.index("let ack_issue"))
        self.assertIn("planned::preload(&plan, &fixture.clients[..3])", fixture)
        self.assertIn("let client = Hc2Client::connect(&adapter, config).await", fixture)
        plan = (self.support / installer.PLANNED).read_text(encoding="utf8")
        self.assertIn("self.clients[slot.endpoint + 3 * lane.unwrap_or(0)]", plan)
        self.assertIn("row.connection_lane = lane", plan)
        ack = (self.support / installer.ACK).read_text(encoding="utf8")
        self.assertIn("valid_counts(Variant::E, before, after, observed[index])", ack)
        self.assertIn("valid_counts(Variant::E, before, after, n)", ack)


if __name__ == "__main__":
    unittest.main()
