"""Transport controls for the single-file S2 exporter and its narrow extension."""

from contextlib import contextmanager
import io
from pathlib import Path
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest

import export

RETAIN = None
SESSION = "od7-h4-000000000000000000000000"
BLOCK = "evidence/block-001.json"


class TransferTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = export.PIPELINE / "section-175c"
        _, cls.controller = export.phase_controller(source, "calibration", extended=True)
        _, cls.historical = export.phase_controller(source, "calibration")

    def setUp(self):
        if RETAIN is None:
            root = self.enterContext(TemporaryDirectory(prefix="od7-export-", dir=export.PIPELINE))
            self.root = Path(root).resolve()
        else:
            self.root = RETAIN / self._testMethodName
            self.root.mkdir()
        self.stage = self.root / "stage"
        self.stage.mkdir()
        self.archive = self.root / export.ARCHIVE
        self.output = self.root / "extracted"
        self.identity = dict(area="attempts", key="synthetic-pair", scope="order176e-offline", session=SESSION)
        self.raw = {
            "attempt-receipt.json": b'{"synthetic":true}\n',
            "evidence/plan.json": b'{"phase":"measurement","synthetic":true}\n',
            "evidence/warmup-plan.json": b'{"phase":"warmup","synthetic":true}\n',
            "evidence/order176b.json": b'{"synthetic":true}\n',
            "evidence/order176e-issue.json": b'{"synthetic":true,"issued":false}\n',
            "order176e-consumed.json": b'{"synthetic":true,"issued":false}\n',
            BLOCK: b'{"synthetic":true,"measurement":null}\n',
            "s2/roster.json": b'{"synthetic":true}\n',
        }
        for name, data in self.raw.items():
            path = self.stage / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(data)

    @contextmanager
    def reject(self, error, pattern=None):
        assertion = self.assertRaisesRegex(error, pattern) if pattern is not None else self.assertRaises(error)
        with assertion as captured:
            yield
        if RETAIN is not None:
            with (self.root / "refusals.log").open("a", encoding="utf-8") as log:
                log.write(f"{type(captured.exception).__name__}: {captured.exception}\n")

    def seal(self, archive=None):
        path = self.archive if archive is None else archive
        export.export_local(self.controller, self.stage, path, self.identity)
        return export.transfer_pins(self.stage, path)

    def verify(self, expected, archive=None, output=None):
        return export.verify_transfer(self.controller, archive or self.archive, output or self.output,
                                      self.identity, expected)

    def rewrite_archive(self, *, omit=None, replace=None):
        """Mutate a copy while keeping the sender's original export receipt."""
        modified = self.root / "modified.tar.gz"
        with tarfile.open(self.archive, "r:gz") as source, tarfile.open(modified, "w:gz") as target:
            for entry in source:
                if entry.name == omit:
                    continue
                if replace is not None and entry.name == replace:
                    target.addfile(entry, io.BytesIO(b"x" * entry.size))
                else:
                    target.addfile(entry, source.extractfile(entry))
        return modified

    def test_exact_extension_and_preserved_default(self):
        for name in export.EXTRA:
            with self.subTest(name=name):
                self.assertFalse(self.historical.export_allowed("attempts", name))
                self.assertTrue(self.controller.export_allowed("attempts", name))
                self.assertFalse(self.controller.export_allowed("builds", name))
        retained = (self.raw.keys() - set(export.EXTRA)) | {"stand-s2/boundaries/finished.json", "s2/release-tick-2.json"}
        for name in sorted(retained):
            self.assertTrue(self.historical.export_allowed("attempts", name))
            self.assertTrue(self.controller.export_allowed("attempts", name))
        for name in ("order176b.json", "evidence/order176e-consumed.json", "evidence/order176e-issue.json.bak",
                     "evidence/preflight.json", "evidence/scope.json", "evidence/owners-block-001-warmup-poll-successors.json",
                     "evidence/secret.pem", "stand-s2/gate/new.json", "scope/evidence/order176b.json"):
            with self.subTest(name=name):
                self.assertFalse(self.controller.export_allowed("attempts", name))
        with self.reject(ValueError, "invalid relative artifact path"):
            self.controller.export_allowed("attempts", "evidence/../order176e-consumed.json")

    def test_roundtrip(self):
        (self.stage / "evidence/preflight.json").write_bytes(b'{"synthetic":true}\n')
        expected = self.seal()
        self.assertEqual(self.verify(expected), expected)
        export.check_order_receipts(self.output)
        self.assertEqual(export.read(self.output / export.RECEIPT)["files"].keys(), self.raw.keys())
        self.assertEqual({name: (self.output / name).read_bytes() for name in self.raw}, self.raw)

    def test_lost_archive(self):
        expected = self.seal()
        with self.reject(FileNotFoundError):
            self.verify(expected, self.root / "lost.tar.gz")
        self.assertFalse(self.output.exists())

    def test_substitute_valid_transfer_with_same_identity(self):
        expected = self.seal()
        (self.stage / export.RECEIPT).unlink()
        (self.stage / BLOCK).write_bytes(b'{"synthetic":true,"measurement":{}}\n')
        substitute = self.root / "substitute.tar.gz"
        replacement = self.seal(substitute)
        self.assertEqual(self.verify(replacement, substitute, self.root / "substitute-data"), replacement)
        with self.reject(ValueError, "compressed transfer SHA differs"):
            self.verify(expected, substitute)
        self.assertFalse(self.output.exists())

    def test_wrong_archive_and_receipt_sha(self):
        expected = self.seal()
        for field, failure in (("archive_sha256", "compressed transfer SHA differs"),
                               ("manifest_sha256", "export receipt SHA differs")):
            with self.subTest(field=field), self.reject(ValueError, failure):
                self.verify(expected | {field: "0" * 64})
            self.assertFalse(self.output.exists())

    def test_wrong_member_count(self):
        expected = self.seal()
        with self.reject(ValueError, "export receipt count differs"):
            self.verify(expected | {"files_checked": expected["files_checked"] - 1})
        self.assertFalse(self.output.exists())

    def test_dropped_member_with_refreshed_transport_sha(self):
        expected = self.seal()
        modified = self.rewrite_archive(omit=BLOCK)
        with self.reject(ValueError, "export receipt listing mismatch"):
            self.verify(expected | {"archive_sha256": export.sha(modified)}, modified)
        self.assertFalse(self.output.exists())

    def test_replaced_same_length_member_with_refreshed_transport_sha(self):
        expected = self.seal()
        modified = self.rewrite_archive(replace=BLOCK)
        with self.reject(ValueError, f"export SHA differs at {BLOCK}"):
            self.verify(expected | {"archive_sha256": export.sha(modified)}, modified)
        self.assertFalse(self.output.exists())

    def test_fresh_seal_cannot_cover_a_missing_mandatory_receipt(self):
        (self.stage / "evidence/warmup-plan.json").unlink()
        self.verify(self.seal())
        with self.reject(ValueError, "missing required order176e export member"):
            export.check_order_receipts(self.output)

    def test_fresh_seal_cannot_cover_different_consumption_bytes(self):
        (self.stage / "order176e-consumed.json").write_bytes(b'{ "synthetic":true, "issued":false }\n')
        self.verify(self.seal())
        with self.reject(ValueError, "issued and consumed receipt bytes differ"):
            export.check_order_receipts(self.output)

    def test_sender_refuses_mutation_after_first_export(self):
        self.seal()
        (self.stage / BLOCK).unlink()
        with self.reject(ValueError, "evidence changed after export"):
            self.seal(self.root / "retry.tar.gz")


if __name__ == "__main__":
    if "--retain" in sys.argv:
        index = sys.argv.index("--retain")
        RETAIN = Path(sys.argv[index + 1]).resolve()
        RETAIN.mkdir()
        del sys.argv[index:index + 2]
    unittest.main()
