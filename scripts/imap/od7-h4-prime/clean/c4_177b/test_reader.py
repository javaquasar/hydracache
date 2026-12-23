"""Offline §177b controls using temporary copies of the private-loopback short archive."""

from pathlib import Path
import shutil
import tarfile
import tempfile
import unittest

from c4_177a import independent as raw
from c4_177a import witness
from c4_177b import reader


ARCHIVE = witness.matrix.SECTION / "section-177a/cycle-04/short/cal-c4-b-128-1"
OUT = witness.matrix.SECTION / "section-177b/tester"


def write(path, value):
    path.write_bytes(raw.canonical(value))


class ReaderTests(unittest.TestCase):
    def setUp(self):
        OUT.mkdir(exist_ok=True, parents=True)
        temp = tempfile.TemporaryDirectory(dir=OUT)
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.source = root / "raw" / ARCHIVE.name
        self.folder = root / "journal" / ARCHIVE.name
        self.folder.mkdir(parents=True)
        shutil.copytree(ARCHIVE, self.source)
        (self.source / "confirmed.json").unlink()
        request = raw.read(self.source / "reserved.json")
        del request["key"]
        request.update(runtime=reader.RUNTIME, local_only=False, stand_authorized=True)
        request["key"] = raw.digest(raw.canonical(request))
        write(self.source / "reserved.json", request)
        self.request = request
        self.request_sha = raw.digest(raw.canonical(request))
        write(self.folder / "reservation.json", dict(
            ordinal=0, attempt_id=self.source.name, key=request["key"], request_sha256=self.request_sha,
            registry_sha256="b" * 64, previous_confirmation_sha256=None))
        self.evidence = self.source / "evidence"
        issue = self.evidence / "issue-consumed.json"
        value = raw.read(issue)
        value.update(runtime=reader.RUNTIME, issue_sha256=self.request_sha, key=request["key"],
                     stand_authorized=True)
        write(issue, value)
        net = self.evidence / "netns.json"
        value = raw.read(net)
        value.update(scope=reader.SCOPE, local_only=False, stand_authorized=True)
        write(net, value)
        for path in self.evidence.glob("block-*/gate-*.json"):
            write(path, raw.read(path) | dict(key=request["key"]))

    def export(self):
        source, folder = self.source, self.folder
        files = raw.inventory(source)
        (source / "SHA256SUMS").write_text(
            "".join(f"{h}  {name}\n" for name, (_, h) in sorted(files.items())
                    if name not in ("reserved.json", "SHA256SUMS")), encoding="utf-8")
        files = raw.inventory(source)
        dest = folder / "export"
        dest.mkdir()
        archive, receipt, model = (dest / name for name in raw.EXPORT_NAMES)
        write(model, witness.make_model(reader.ROWS[source.name], source))
        with tarfile.open(archive, "x:gz") as packed:
            for name in sorted(files):
                packed.add(source / name, arcname=name, recursive=False)
        write(receipt, dict(schema=1, attempt_id=source.name, key=self.request["key"],
                            request_sha256=self.request_sha, native_sha256=self.request["native_sha256"],
                            archive_bytes=archive.stat().st_size, archive_sha256=raw.sha(archive),
                            model_sha256=raw.sha(model), files=files, complete=True, local_only=False,
                            stand_authorized=True, qualification=False))
        return dict(attempt_id=source.name, key=self.request["key"], request_sha256=self.request_sha,
                    status="delivered", local_only=False, receipt_sha256=raw.sha(receipt))

    def invoke(self, response):
        return reader.check(self.source, self.request, self.folder, response)

    def test_short_fixture_before_confirmation(self):
        result = self.invoke(self.export())
        self.assertTrue(result["passed"] and result["network"]["passed"])
        self.assertEqual((result["confirmed_phases"], result["map_observations"]), (8, 15))
        self.assertEqual(sum(p["count"] for p in result["phases"]), 5180)
        self.assertEqual(result["network"]["effective_rtt_ns"], 199936)
        self.assertGreater(result["space"]["minimum_free_bytes"], result["space"]["required_bytes"])
        self.assertTrue(result["model"]["model_only"])
        self.assertFalse((self.folder / "confirmation.json").exists())

    def test_other_scope_is_refused(self):
        self.request["local_only"] = True
        with self.assertRaisesRegex(ValueError, "request scope"):
            self.invoke({})

    def test_full_position_is_refused(self):
        self.request["attempt_id"] = "full-c4-b-128-1"
        with self.assertRaisesRegex(ValueError, "four ordered short positions"):
            self.invoke({})

    def test_detached_response_is_refused(self):
        response = self.export()
        response["key"] = "0"*64
        with self.assertRaisesRegex(ValueError, "response is not bound"):
            self.invoke(response)

    def test_map_retry_even_with_valid_export_is_refused(self):
        path = self.evidence / "owners-settled.json"
        retried = raw.read(path)
        retried["Ok"]["observation"]["pages"][2]["conflicts"] = 1
        write(path, retried)
        with self.assertRaisesRegex(ValueError, "owner pagination retried|ownership conflict"):
            self.invoke(self.export())

    def test_missing_active_tc_samples_even_with_valid_export(self):
        path = self.evidence / "netns.json"
        record = raw.read(path)
        record["samples"] = record["samples"][:2]
        write(path, record)
        with self.assertRaisesRegex(ValueError, "lacks two samples"):
            self.invoke(self.export())

    def test_duplicate_original_get_id_inside_sealed_export(self):
        path = self.evidence / "block-000/measurement.json"
        record = raw.read(path)
        record["phase"]["attempts"][1]["id"] = 0
        write(path, record)
        with self.assertRaisesRegex(ValueError, "GET ID|row ID"):
            self.invoke(self.export())

    def test_corrupt_gzip_trailer_with_updated_receipt(self):
        response = self.export()
        folder = self.folder / "export"
        archive = folder / "evidence.tar.gz"
        archive.write_bytes(archive.read_bytes()[:-1])
        receipt = folder / "export-receipt.json"
        data = raw.read(receipt) | dict(archive_bytes=archive.stat().st_size, archive_sha256=raw.sha(archive))
        write(receipt, data)
        response["receipt_sha256"] = raw.sha(receipt)
        with self.assertRaisesRegex(ValueError, "gzip"):
            self.invoke(response)

    def test_window_read_one_ns_inside_clock_uncertainty(self):
        path = self.evidence / "block-000/warmup.json"
        record = raw.read(path)
        ending_min = min(record["resources"]["window_end"], key=lambda item: item["read_begin_mono_ns"])
        clock = record["clock"]
        ending_min["read_begin_mono_ns"] = (clock["bridge_after_ns"] + clock["start_lead_ns"] +
                                           record["window_end_ns"] - 1)
        write(path, record)
        with self.assertRaisesRegex(ValueError, "CPU sample crossed"):
            self.invoke(self.export())
