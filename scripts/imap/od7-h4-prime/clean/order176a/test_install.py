"""Focused setup tests for the pinned §176a installer."""

import hashlib
from pathlib import Path
import tarfile
import unittest
from unittest.mock import Mock

import install


def entry(name, kind=tarfile.REGTYPE):
    row = tarfile.TarInfo(name)
    row.type = kind
    return row


class PinnedOverlay(unittest.TestCase):
    def index(self, *files):
        archive = Mock()
        archive.getmembers.return_value = files
        return install.file_index(archive)

    def test_regular_distinct_files(self):
        rows = [entry("Cargo.toml"), entry("crates/test.rs"), entry(".cargo/config.toml")]
        self.assertEqual(self.index(*rows), {row.name: row for row in rows})

    def test_rejects_noncanonical_file_names_and_nonregular_members(self):
        for row in (
            entry("/rooted"),
            entry("root/../escape"),
            entry("root//ambiguous"),
            entry("root/./ambiguous"),
            entry("relative\\ambiguous"),
            entry("relative:ambiguous"),
            entry("link", tarfile.SYMTYPE),
            entry("directory", tarfile.DIRTYPE),
        ):
            with self.subTest(row=row.name):
                with self.assertRaisesRegex(ValueError, "unsafe"):
                    self.index(row)

    def test_rejects_duplicates_even_with_case_variation(self):
        for name in ("path/Cargo.toml", "path/CARGO.toml"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.index(entry("path/Cargo.toml"), entry(name))

    def test_verified_input_hash(self):
        here = Path(__file__)
        expected = hashlib.sha256(here.read_bytes()).hexdigest()
        install.check_file(here, expected)
        with self.assertRaisesRegex(ValueError, "pinned input"):
            install.check_file(here, "0" * 64)

    def test_setup_fails_before_creating_dest_if_order_differs(self):
        root = Path.cwd()
        archived = root / "target/od7-pipeline-075/section-175c"
        if not archived.is_dir():
            self.skipTest("snapshot inputs are restored separately")
        dest = root / "target/od7-pipeline-075/section-176a/developer/never-created"
        self.assertFalse(dest.exists())
        with self.assertRaisesRegex(ValueError, "pinned input"):
            install.install(
                archived / "source-s2-175c/source.tar.gz",
                archived / "s2-175c-be/attempts/comparison-e-linux-1/archive/evidence.tar.gz",
                Path(__file__),
                dest,
            )
        self.assertFalse(dest.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
