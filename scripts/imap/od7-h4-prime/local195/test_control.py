"""Admission and loss-of-evidence controls. No test starts a daemon."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import control
import test_place


class Controls(unittest.TestCase):
    def test_reserve_and_filesystem(self):
        for kind, size in [("ext4", control.RESERVE), ("tmpfs", control.RESERVE - 1)]:
            with self.assertRaises(ValueError):
                control.storage(kind, size, "tmpfs")
        control.storage("tmpfs", control.RESERVE, "tmpfs")

    def test_foreign_registration_and_lost_receipt(self):
        for foreign in [True, False]:
            case = test_place.Placement()
            case.setUp()
            self.addCleanup(case.doCleanups)
            path = case.root / "connect-194.jsonl"
            lines = path.read_text().splitlines()
            if foreign:
                lines[0] = lines[0].replace(case.grid["registration_sha256"], "0" * 64)
            else:
                lines.pop()
            path.write_text("\n".join(lines) + "\n")
            with self.assertRaises(ValueError):
                case.prepare()
            self.assertFalse((case.root / "placed").exists())

    def test_lost_transfer_and_private_files(self):
        control.DATA.mkdir(exist_ok=True, parents=True)
        with tempfile.TemporaryDirectory(dir=control.DATA) as tmp:
            root, diag, dest = [Path(tmp) / s for s in ["root", "diag", "dest"]]
            for folder in (root, root / "private", diag, dest):
                folder.mkdir()
            (root / "private/test.key").touch()
            (diag / "off.tsv").touch()
            (root / "h6-series.json").write_text("{}")
            with patch.object(control.shutil, "copyfile", lambda *_: None):
                with self.assertRaisesRegex(ValueError, "transfer differs"):
                    control.export(root, diag, dest)
            self.assertFalse((dest / "export.json").exists())
            self.assertNotIn("private", (dest / "source.json").read_text())
            repeat = dest / "repeat"
            repeat.mkdir()
            self.assertEqual(control.export(root, diag, repeat), control.sha(root / "h6-series.json"))
            self.assertTrue((repeat / "diag/off.tsv").is_file())
            self.assertFalse((repeat / "evidence/private").exists())


if __name__ == "__main__":
    unittest.main()
