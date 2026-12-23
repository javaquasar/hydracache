"""Exercise the installer against both sealed §170 inputs and against drift."""
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import install


ARCHIVES = Path("target/od7-pipeline-075/section-170")
OUTPUTS = {
    "obs01": "626fd1c25e3733830f48a37715242e62afc11263ecdc182d9d12e5910eb447b1",
    "obs02": "013eac52025ff4ea2bef53b79f5416140c04263107585b248f52e8b36be022c2",
}


def fixture(build):
    with tarfile.open(ARCHIVES / (build + "-overlay.tar.gz")) as archive:
        return archive.extractfile("src/" + install.FIXTURE.as_posix()).read()


class Installer(unittest.TestCase):
    def root(self):
        temporary = tempfile.TemporaryDirectory(dir="target")
        self.addCleanup(temporary.cleanup)
        work = Path(temporary.name).resolve()
        (work / "owned-172").write_text(install.MARKER, encoding="utf-8")
        self.enterContext(patch.object(install, "WORK", work))
        return work

    def stage(self, work, build, data):
        src = work / build / "src"
        target = src / install.FIXTURE
        target.parent.mkdir(parents=True)
        target.write_bytes(data)
        return src, target

    def test_exact_sealed_overlay_in_both_builds(self):
        work = self.root()
        for build, pin in OUTPUTS.items():
            src, target = self.stage(work, build, fixture(build))
            note = install.install(src, build)
            self.assertEqual(note["output_sha256"], pin)
            content = target.read_text(encoding="utf-8")
            self.assertEqual(content.count("const RATE: f64 = 1_745.185_762_579_507 / 4.0;"), 1)
            self.assertIn('Ok("25")', content)
            self.assertIn('AbsolutePacer::start_on(clock, count, RATE, pacer_cpu)', content)
            self.assertLess(content.index(".check(\"before-preload\""),
                            content.index("if observed_term != expected_term"))
            self.assertLess(content.index("if observed_term != expected_term"),
                            content.index("planned::preload"))
            with self.assertRaisesRegex(ValueError, "pinned"):
                install.install(src, build)
            self.assertEqual(install.digest(target.read_bytes()), pin)

    def test_changed_source_is_left_intact(self):
        work = self.root()
        changed = fixture("obs01") + b"\n"
        src, target = self.stage(work, "obs01", changed)
        with self.assertRaisesRegex(ValueError, "pinned"):
            install.install(src, "obs01")
        self.assertEqual(target.read_bytes(), changed)

    def test_unowned_destination_refused(self):
        work = self.root()
        original = fixture("obs02")
        src, target = self.stage(work, "obs02", original)
        (work / "owned-172").write_text("wrong", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "owned"):
            install.install(src, "obs02")
        self.assertEqual(target.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
