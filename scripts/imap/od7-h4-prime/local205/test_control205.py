"""Synthetic parent tests. No subprocess, native work or active wait."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import control205 as c


class Short(io.BytesIO):
    def write(self, data):
        return super().write(data[:-1])


class Lost(io.BytesIO):
    def write(self, data):
        return len(data)


class TestParent(unittest.TestCase):
    def test_write_fail_closed(self):
        for stream in (Short(), Lost()):
            with self.assertRaises(ValueError):
                c.persist(stream, b"record\n")
        ok = io.BytesIO()
        for b in (b"one\n", b"two\n"):
            c.persist(ok, b)
        self.assertEqual(ok.getvalue(), b"one\ntwo\n")

    def test_partial_export(self):
        with tempfile.TemporaryDirectory(dir=".") as name:
            folder = Path(name)
            src = folder/"src"
            src.mkdir()
            (src/"prefix").write_bytes(b"partial")
            self.assertEqual(c.copy_checked(src, folder/"good"), c.digests(src))
            with patch.object(c.shutil, "copyfile", lambda a, b: b.write_bytes(b"")):
                with self.assertRaisesRegex(ValueError, "export"):
                    c.copy_checked(src, folder/"bad")

    def test_no_catchup(self):
        gaps = [10, 20]
        previous = [{"outer_finish_ns": 200}]
        self.assertIsNone(c.goal("A", [], gaps))
        self.assertIsNone(c.goal("B", previous, gaps))
        self.assertEqual(c.goal("A", previous, gaps), 210)
        previous.append({"outer_finish_ns": 300})
        self.assertEqual(c.goal("A", previous, gaps), 320)
        with patch.object(c, "CLOCK", return_value=321), patch.object(c.time, "sleep") as pause:
            c.wait_until(320)
            c.wait_until(None)
            pause.assert_not_called()

    def test_invalid_export_stops_next_series(self):
        with tempfile.TemporaryDirectory(dir=".") as name:
            root = Path(name)
            src = root/"worker"
            src.write_bytes(b"fake")
            reg = {"binary": c.sha(src)}
            c.save(root/"seal", reg)
            env = dict(free=2**30, affinity=[2], boot_id="fake")
            def attempt(folder, *args):
                (folder/"raw.jsonl").write_bytes(b"one\n")
                return dict(status="complete", recorded=24)
            def fail_export(*args):
                raise ValueError("short export")
            with patch.multiple(c, SOURCE=src, OUT=root/"out", LOCK=root/"seal"), \
                    patch.object(c, "registration", return_value=reg), \
                    patch.object(c, "environment", return_value=env), \
                    patch.object(c.tempfile, "mkdtemp", return_value=str(root)), \
                    patch.object(c, "run_one", side_effect=attempt) as once, \
                    patch.object(c, "copy_checked", side_effect=fail_export), \
                    patch.object(c.shutil, "disk_usage", return_value=type("Space", (), {"free": 2**30})), \
                    patch.object(c, "local_device", return_value=-1):
                with self.assertRaisesRegex(ValueError, "short export"):
                    c.run(c.sha(root/"seal"))
                self.assertEqual(once.call_count, 1)
                self.assertEqual(c.get(root/"out/campaign.json")["status"], "stop")
                self.assertEqual((root/"series-01/raw.jsonl").read_bytes(), b"one\n")
