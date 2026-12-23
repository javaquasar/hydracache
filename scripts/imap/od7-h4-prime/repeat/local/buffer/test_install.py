"""Verify the overlay against the archived source, including fail-closed edits."""

import os
from pathlib import Path
import tarfile
import tempfile
import unittest

import install

ROOT = install.HERE.parents[5]
STAGE = ROOT / "target/od7-pipeline-075"
ARCHIVE = STAGE / "section-161/source-plain-04/source.tar.gz"
WORK = STAGE / "section-162/buffer-dev"


class InstallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        WORK.mkdir(parents=True, exist_ok=True)
        with tarfile.open(ARCHIVE) as archive:
            cls.baselines = {}
            for file in install.PINS:
                info = archive.getmember(file)
                if not info.isfile():
                    raise RuntimeError(f"source is not a regular file: {file}")
                cls.baselines[file] = archive.extractfile(info).read()

    def tree(self):
        temp = tempfile.TemporaryDirectory(dir=WORK, prefix="install-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        for file, body in self.baselines.items():
            dest = root / file
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(body)
        return root

    def test_exact_inputs_derive_repeatable_overlay(self):
        root = self.tree()
        other = self.tree()
        receipt = install.materialize(root)
        self.assertEqual(receipt, install.materialize(other))
        self.assertEqual(set(install.PINS), set(receipt["base"]))
        self.assertEqual(len(receipt["overlay"]), len(receipt["base"]) + 1)
        for name, pin in receipt["overlay"].items():
            self.assertEqual(install.sha((root / name).read_bytes()), pin)
        driver = (root / f"{install.RAFT}od7_read_trace.rs").read_text("utf8")
        self.assertIn('if buffer_enabled()', driver)
        self.assertIn('message.record("send_started", format_args!(""));', driver)
        self.assertIn('message.record_typed("send_started", MessageFields::Started);', driver)
        self.assertLess(driver.index("BUFFER_EPOCH.store(0"), driver.index("rows.drain"))
        self.assertLess(driver.index("rows.drain"), driver.index("capture.output.flush"))
        with self.assertRaisesRegex(ValueError, "previous §161 shape differs"):
            install.materialize(root)

    def test_modified_final_anchor_leaves_all_files_unchanged(self):
        root = self.tree()
        changed = install.TESTS + "imap_od7_ax42_support.rs"
        (root / changed).write_bytes(self.baselines[changed] + b"\n// changed\n")
        prior = {name: (root / name).read_bytes() for name in install.PINS}
        with self.assertRaisesRegex(ValueError, "previous §161 shape differs"):
            install.materialize(root)
        self.assertEqual(prior, {name: (root / name).read_bytes() for name in install.PINS})
        self.assertFalse((root / "od7-local-buffer-overlay.json").exists())
        self.assertFalse((root / f"{install.RAFT}od7_local_typed_buffer.rs").exists())

    def test_existing_checkout_is_rejected(self):
        for root in (ROOT, ROOT.parent):
            with self.assertRaisesRegex(ValueError, "disposable source extraction"):
                install.materialize(root)

    def test_preexisting_destination_is_rejected(self):
        root = self.tree()
        dest = root / f"{install.RAFT}od7_local_typed_buffer.rs"
        dest.write_text("untouched", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "destination must be absent"):
            install.materialize(root)
        self.assertEqual("untouched", dest.read_text("utf8"))
        self.assertEqual(self.baselines, {name: (root / name).read_bytes() for name in install.PINS})

    @unittest.skipIf(os.name == "nt", "symlink creation may require a local Windows privilege")
    def test_symlink_is_rejected(self):
        root = self.tree()
        affected = root / f"{install.RAFT}lib.rs"
        original = affected.with_name("untouched.rs")
        affected.rename(original)
        affected.symlink_to(original)
        with self.assertRaisesRegex(ValueError, "previous §161 shape differs"):
            install.materialize(root)
        self.assertEqual(self.baselines[install.RAFT + "lib.rs"], original.read_bytes())


if __name__ == "__main__":
    unittest.main()
