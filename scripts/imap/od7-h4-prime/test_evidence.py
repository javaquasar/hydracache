"""Preservation must reject missing, extra or changed files before interpretation."""

import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
import zipfile

import evidence as ev


class Evidence(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_digest_and_listing_are_both_mandatory(self):
        p = self.root / "trial.log"
        p.write_bytes(b"first failure")
        z = self.root / "case.zip"
        meta = ev.pack(z, {"run/trial.log": p})
        dst = self.root / "case"
        ev.restore(z, meta["sha256"], dst)
        self.assertEqual(p.read_bytes(), (dst / "run/trial.log").read_bytes())
        with self.assertRaises(FileExistsError):
            ev.restore(z, meta["sha256"], dst)
        with zipfile.ZipFile(z, "a") as out:
            out.writestr("extra", b"unbound")
        for checksum in (meta["sha256"], ev.file_sha(z)):
            with self.assertRaises(ValueError):
                ev.restore(z, checksum)

    def test_names_must_be_portable(self):
        for names in (["x/S", "x/s"], ["../s"], ["/data"], [r"..\x"], ["x/CON.dat"], ["c:/abc"]):
            with self.subTest(names=names), self.assertRaises(ValueError):
                ev.names_ok(names)

    def make_raw(self, bad):
        raw = self.root / ev.RAW
        identity = dict(key="sample", scope="demo", area="attempts", session="test")
        seal = json.dumps(dict(identity, schema_version=1, files={
            "test/a": dict(bytes=3, sha256=hashlib.sha256(b"old").hexdigest())})).encode()
        with tarfile.open(raw, mode="w:gz") as tg:
            for name, data in [(ev.RECEIPT, seal), ("test/a", b"new" if bad else b"old")]:
                member = tarfile.TarInfo(name)
                member.size = len(data)
                tg.addfile(member, io.BytesIO(data))
        meta = dict(identity, archive_sha256=ev.file_sha(raw),
                    manifest_sha256=hashlib.sha256(seal).hexdigest(), files_checked=1)
        (self.root / ev.TRANSFER).write_text(json.dumps(meta), encoding="utf8")

    def test_new_outer_digest_does_not_replace_inner_claim(self):
        self.make_raw(True)
        with self.assertRaisesRegex(ValueError, "raw data drift"):
            ev.extract_transfer(self.root)

    def test_restored_bytes_must_match_archive(self):
        self.make_raw(False)
        self.assertEqual(ev.extract_transfer(self.root, expand=True)["files"], 1)
        (self.root / "data/test/a").write_bytes(b"new")
        with self.assertRaisesRegex(ValueError, "expanded data drift"):
            ev.extract_transfer(self.root)
