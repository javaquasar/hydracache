"""Verify the frozen clean overlay before any Rust execution."""

import hashlib
from pathlib import Path
import tarfile
import unittest
from unittest.mock import Mock, patch

import install


def member(name, kind=tarfile.REGTYPE):
    row = tarfile.TarInfo(name)
    row.type = kind
    return row


class PinnedOverlay(unittest.TestCase):
    def index(self, *files):
        archive = Mock()
        archive.getmembers.return_value = files
        return install.file_index(archive)

    def test_regular_distinct_files(self):
        rows = [member("Cargo.toml"), member("crates/test.rs"), member(".cargo/config.toml")]
        self.assertEqual(self.index(*rows), {row.name: row for row in rows})

    def test_rejects_noncanonical_file_names_and_types(self):
        for row in (member("/outside"), member("a/../outside"), member("c:\\outside"),
                    member("a//b"), member("a/./b"), member("link", tarfile.SYMTYPE),
                    member("hardlink", tarfile.LNKTYPE), member("directory", tarfile.DIRTYPE)):
            with self.subTest(row=row.name), self.assertRaises(ValueError):
                self.index(row)

    def test_rejects_exact_and_casefold_duplicates(self):
        for second in ("a.rs", "A.rs"):
            with self.subTest(second=second), self.assertRaises(ValueError):
                self.index(member("a.rs"), member(second))

    def test_matrix_has_its_own_pin_before_extraction(self):
        inputs = [Path(name) for name in ("source", "evidence", "order", "matrix")]
        dest = Mock()
        reported = []
        def check(path, expected):
            reported.append((path, expected))
            if path.name == "matrix":
                raise ValueError("matrix mismatch")
        with patch.object(install, "check_file", side_effect=check), \
                patch.object(tarfile, "open") as opener:
            with self.assertRaisesRegex(ValueError, "matrix mismatch"):
                install.install(*inputs, dest)
            opener.assert_not_called()
            dest.mkdir.assert_not_called()
        self.assertEqual(reported, list(zip(inputs, (install.SOURCE_SHA, install.EVIDENCE_SHA,
                                                      install.ORDER_SHA, install.MATRIX_SHA))))

    def test_exact_hash_only(self):
        path = Mock()
        path.name = "matrix.csv"
        correct = hashlib.sha256(b"matrix").hexdigest()
        with patch.object(install, "digest", return_value=correct):
            install.check_file(path, correct)
            with self.assertRaisesRegex(ValueError, "matrix.csv"):
                install.check_file(path, "0" * 64)

    def test_source_anchor_must_be_unique(self):
        for data in (b"other text", b"before before"):
            file = Mock()
            file.name = "fixture.rs"
            file.read_bytes.return_value = data
            with self.assertRaisesRegex(ValueError, "lost its source anchor"):
                install.replace_once(file, b"before", b"after")
            file.write_bytes.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
