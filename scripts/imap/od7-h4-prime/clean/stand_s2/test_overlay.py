"""Offline tests against the sealed §175 archive with the frozen S2 overlay."""

import json
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

import overlay

PROJECT = overlay.HERE.parents[4]
BASE = PROJECT / "target/od7-pipeline-075/section-175/source-plain-175"
S2_INSTALLER = overlay.HERE.parent / "s2/install.py"


class StandOverlayTest(unittest.TestCase):
    def test_from_sealed_source_and_reject_repeat(self):
        with tempfile.TemporaryDirectory() as root:
            src = Path(root).resolve() / "src"
            src.mkdir()
            with tarfile.open(BASE / "source.tar.gz") as archive:
                archive.extractall(src, filter="data")

            with self.assertRaisesRegex(ValueError, "regular source file"):
                overlay.install(src)
            subprocess.run(
                [sys.executable, "-B", str(S2_INSTALLER), str(src),
                 "--source-lock", str(BASE / "source-lock.json")],
                check=True, capture_output=True, text=True,
            )
            base_receipt = (src / overlay.BASE_RECEIPT).read_bytes()
            base = json.loads(base_receipt)
            initial = {name: (src / name).read_bytes() for name in base["files"]}

            target = src / overlay.HARNESS
            target.write_bytes(initial[overlay.HARNESS] + b"\n")
            with self.assertRaisesRegex(ValueError, "differs from its receipt"):
                overlay.install(src)
            self.assertFalse((src / overlay.RECEIPT).exists())
            self.assertEqual((src / overlay.FIXTURE).read_bytes(), initial[overlay.FIXTURE])
            target.write_bytes(initial[overlay.HARNESS])

            receipt = overlay.install(src)
            self.assertEqual(json.loads((src / overlay.RECEIPT).read_bytes()), receipt)
            self.assertEqual(receipt["profile"], "clean-s2-stand-evidence")
            self.assertEqual(receipt["base_receipt_sha256"], overlay.sha(base_receipt))
            self.assertEqual((src / overlay.BASE_RECEIPT).read_bytes(), base_receipt)
            modified = {overlay.LAUNCHER, overlay.FIXTURE, overlay.HARNESS}
            self.assertEqual(set(receipt["files"]), modified)
            self.assertEqual(receipt["files"], {
                name: overlay.sha((src / name).read_bytes()) for name in modified
            })
            source_lock = json.loads((BASE / "source-lock.json").read_bytes())["files"]
            intact = {name: stamp["sha256"] for name, stamp in source_lock.items()
                      if name not in overlay.S2_FILES}
            intact.update({name: base["files"][name] for name in overlay.S2_FILES - modified})
            self.assertEqual(intact, {name: overlay.sha((src / name).read_bytes()) for name in intact})

            after = (src / overlay.FIXTURE).read_bytes()
            before = initial[overlay.FIXTURE]
            start = b"    let expected_value_sha256 = crate::sha256_hex(&planned::payload(SEED, PAYLOAD_BYTES, 0));"
            end = b"pub(crate) async fn run() {"
            self.assertEqual(before[before.index(start):before.index(end)], after[after.index(start):after.index(end)])
            self.assertIn(b"if !local {\n        crate::od7_s2::stand::begin", after)
            self.assertLess(after.index(b'write_json(&output.join("s2-admission.json")'),
                            after.index(b"stand::admitted()"))
            self.assertLess(after.index(b"stand::admitted()"), after.index(start))
            self.assertLess(after.index(b"stand::finish()"), after.index(b"let export = match"))
            with self.assertRaisesRegex(ValueError, "already overlaid"):
                overlay.install(src)


if __name__ == "__main__":
    unittest.main()
