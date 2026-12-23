import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest

import fixture_install as fixture


FILES = {
    f"{fixture.SUPPORT}/imap_od7_{name}.rs"
    for name in ("ax42", "fixed_owners", "measurement", "planned")
}


def hashes(source):
    return {name: hashlib.sha256((source / name).read_bytes()).hexdigest() for name in FILES}


class FixtureInstallerTest(unittest.TestCase):
    def setUp(self):
        fixture.DEVELOPER.mkdir(parents=True, exist_ok=True)
        directory = tempfile.TemporaryDirectory(prefix="c4-install-test-", dir=fixture.DEVELOPER)
        self.addCleanup(directory.cleanup)
        self.copy = Path(directory.name)
        for name in FILES:
            target = self.copy / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(fixture.ROOT / name, target)

    def test_check_and_apply_attest_exactly_four_fixture_files(self):
        original = hashes(self.copy)
        expected = fixture.prepare(self.copy)
        self.assertEqual(expected["input_sha256"], original)
        self.assertEqual(hashes(self.copy), original)
        self.assertFalse((self.copy / fixture.RECEIPT).exists())
        self.assertEqual(fixture.prepare(self.copy, apply=True), expected)
        self.assertEqual(hashes(self.copy), expected["output_sha256"])
        self.assertTrue(all(original[name] != hashes(self.copy)[name] for name in FILES))
        self.assertEqual(
            json.loads((self.copy / fixture.RECEIPT).read_text(encoding="utf-8")), expected
        )
        self.assertEqual(
            {path.relative_to(self.copy).as_posix() for path in self.copy.rglob("*") if path.is_file()},
            FILES | {fixture.RECEIPT},
        )
        with self.assertRaisesRegex(ValueError, "must be fresh"):
            fixture.prepare(self.copy, apply=True)

    def test_missing_or_duplicate_last_file_anchor_prevents_all_writes(self):
        path = self.copy / fixture.SUPPORT / "imap_od7_measurement.rs"
        baseline = path.read_bytes()
        anchor = b"    fn finish_noop(mut row: Attempt, start: Instant) -> Attempt {"
        self.assertEqual(baseline.count(anchor), 1)
        for broken in (baseline.replace(anchor, b""), baseline + b"\n" + anchor):
            with self.subTest(length=len(broken)):
                path.write_bytes(broken)
                before = hashes(self.copy)
                with self.assertRaisesRegex(ValueError, "expected exactly one C4 anchor"):
                    fixture.prepare(self.copy, apply=True)
                self.assertEqual(hashes(self.copy), before)
                self.assertFalse((self.copy / fixture.RECEIPT).exists())

    def test_refuses_to_edit_primary_checkout_or_git_worktree(self):
        with self.assertRaisesRegex(ValueError, "disposable copy"):
            fixture.prepare(fixture.ROOT, apply=True)
        (self.copy / ".git").write_text("gitdir: deliberately unused", encoding="utf-8")
        before = hashes(self.copy)
        with self.assertRaisesRegex(ValueError, "disposable copy"):
            fixture.prepare(self.copy, apply=True)
        self.assertEqual(hashes(self.copy), before)

    def test_refuses_an_observer_overlay_without_its_receipt(self):
        ax42 = self.copy / fixture.SUPPORT / "imap_od7_ax42.rs"
        with ax42.open("ab") as stream:
            stream.write(b"\n// HYDRACACHE_OD7_H4_PRIME_OBSERVER_DIR\n")
        before = hashes(self.copy)
        with self.assertRaisesRegex(ValueError, "requires the plain source copy"):
            fixture.prepare(self.copy, apply=True)
        self.assertEqual(hashes(self.copy), before)


if __name__ == "__main__":
    unittest.main()
