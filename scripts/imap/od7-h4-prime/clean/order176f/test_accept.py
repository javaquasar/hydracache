"""Offline controls using retained observations and explicitly unissued exports."""

from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

import accept


ROOT = Path("target/od7-pipeline-075")
FROZEN = ROOT / "section-176e/rust01/export"
HISTORY = ROOT / "section-175c/s2-175c-cal/attempts/calibration-e-linux/archive/data"
DRY = ROOT / "section-176e/exporter/dry-01/original-complete"
WORK = ROOT / "section-176f/developer"
read = accept.m.read


class RetainedCalibration(unittest.TestCase):
    def test_native_original_windows_match_frozen_plan(self):
        r = accept.reader
        selected = r.archived_get.series_inputs(FROZEN)[accept.CALIBRATIONS[0]]
        run = read(HISTORY / "evidence/run.json")
        cfg = read(HISTORY / "config.json")
        env = r.verify_resource_views(HISTORY, selected, run, cfg, True, expected_test="od7_h4_ax42_pair")
        pin = {"reference_sha256": run["reference_sha256"]}
        states, windows = [], []
        ranks = r.Ranks()
        for i, arm in enumerate(cfg["order"]):
            block = read(HISTORY / f"evidence/block-{i:03}.json")
            r.archive_c.check_readiness(block, selected["plans"]["measurement"]["placement"]["leader"]["epoch"])
            for phase in r.PHASES:
                raw = block[phase]
                offsets = "scheduled_ns" if phase == "measurement" else "warmup_scheduled_ns"
                plan = selected["plans"][phase]
                stats = r.archived_get.phase_outcome(raw, plan, selected["mapping"][offsets], require_full=True)
                ack = read(HISTORY / f"evidence/quickack-block-{i:03}-{phase}.json")
                r.archived_get.quickack(ack, pin["reference_sha256"], stats, plan)
                states.append((i, phase, raw))
                windows.append(r.block_window(raw, arm, i, phase))
            ranks.add(arm, block["measurement"])
        self.assertEqual(r.observed_cpu(HISTORY, states, run, env, pin), dict(verified=8, failed=[]))
        self.assertEqual(ranks.summarize()["denominator"]["A"]["all"], 2048)
        self.assertEqual(ranks.summarize()["denominator"]["B"]["all"], 2048)
        peaks = r.observed_storage(HISTORY, read(HISTORY / "export-receipt.json"), windows=windows)
        receipt = read(HISTORY / "attempt-receipt.json")
        accept.verify_reserves(HISTORY, dict(peaks=peaks, drain_ns=max(w["drain_ns"] for w in windows),
            elapsed_ns=r.nanos_since(receipt["started_utc"], receipt["finished_utc"])))
        accept.verify_rate(HISTORY, {"operations_per_block": 1024})

    def test_rate_refuses_one_slow_block(self):
        with TemporaryDirectory(dir=WORK) as work:
            data = Path(work)
            (data / "evidence").mkdir()
            for path in (HISTORY / "evidence").glob("block-*.json"):
                shutil.copyfile(path, data / "evidence" / path.name)
            block = data / "evidence/block-001.json"
            changed = read(block)
            changed["measurement"]["phase"]["attempts"][-1]["released_ns"] += 100_000_000
            block.write_bytes(accept.ap.raw(changed))
            with self.assertRaisesRegex(ValueError, "block 1 issued rate"):
                accept.verify_rate(data, {"operations_per_block": 1024})

    def test_foreign_position_is_refused_before_any_file_access(self):
        with self.assertRaisesRegex(ValueError, "only the two S2 calibration positions"):
            accept.precheck(None, None, None, None, "aa-1-original")

    def test_exact_transcript_and_runtime_marker(self):
        with TemporaryDirectory(dir=WORK) as work:
            data = Path(work)
            (data / "evidence").mkdir()
            seal = data / "evidence/manifest.json"
            shutil.copyfile(HISTORY / "evidence/manifest.json", seal)
            receipt = read(HISTORY / "attempt-receipt.json")
            spec = receipt["attempt"]
            build = read(HISTORY / "evidence/owners-reference.json")["reference"]["build"]
            stdout = (HISTORY / "harness.stdout.log").read_text(encoding="utf-8")
            prior = "test od7_h4_ax42_pair ... "
            marker = "OD7_CALIBRATION_RUNTIME multi_thread workers=4"
            valid = stdout.replace(prior, f"test {accept.ap.ISSUED} ... {marker}\n")
            (data / "harness.stderr.log").write_bytes(b"")
            transcript = data / "harness.stdout.log"
            transcript.write_text(valid, encoding="utf-8")
            accept.verify_transcript(data, spec, build)
            for label, altered in (
                ("old target", valid.replace(accept.ap.ISSUED, "od7_h4_ax42_pair")),
                ("wrong workers", valid.replace("workers=4", "workers=3")),
                ("duplicate marker", valid.replace(marker, marker + "\n" + marker)),
                ("skipped workload", valid.replace("running 1 test", "running 1 test\nSKIP")),
            ):
                with self.subTest(label=label):
                    transcript.write_text(altered, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "harness provenance"):
                        accept.verify_transcript(data, spec, build)


class TransferControls(unittest.TestCase):
    def setUp(self):
        self.work = TemporaryDirectory(dir=WORK)
        self.addCleanup(self.work.cleanup)
        self.archive = Path(self.work.name) / "archive"
        self.archive.mkdir()
        self.data = self.archive / "data"
        shutil.copytree(DRY / "data", self.data)
        self.tar = self.archive / "evidence.tar.gz"
        shutil.copyfile(DRY / self.tar.name, self.tar)
        self.ticket = self.archive / "verified-transfer.json"
        dry = read(DRY / "local-transfer.json")
        seal = read(self.data / "export-receipt.json")
        self.identity = {k: seal[k] for k in accept.IDENTITY if k != "byte_limit"} | {"byte_limit": 512 << 20}
        self.transfer = self.identity | {k: dry[k] for k in ("files_checked", "archive_sha256", "manifest_sha256")}
        self.ticket.write_bytes(accept.ap.raw(self.transfer))
        _, self.controller = accept.export.phase_controller(ROOT / "section-175c", "calibration", extended=True)

    def test_transport_compatible_unissued_model_still_refused_by_reader(self):
        self.assertEqual(accept.verify_transfer(self.controller, self.archive, self.identity), self.transfer)
        pin = {k: "0" * 64 for k in accept.reader.PIN_FIELDS if k.endswith("_sha256")}
        pin.update(schema="od7-176e-reader-v1", position="calibration-1-original",
                   build={"daemon_sha256": "0" * 64, "harness_sha256": "0" * 64})
        with self.assertRaisesRegex(ValueError, "model or planned-only evidence"):
            accept.reader.position(self.data, pin, FROZEN)

    def test_wrong_transfer_identity(self):
        with self.assertRaisesRegex(ValueError, "identity differs"):
            accept.verify_transfer(self.controller, self.archive, self.identity | {"key": "wrong"})

    def test_wrong_compressed_sha(self):
        with self.tar.open("ab") as stream:
            stream.write(b"tamper")
        with self.assertRaisesRegex(ValueError, "compressed transfer SHA"):
            accept.verify_transfer(self.controller, self.archive, self.identity)

    def test_wrong_extracted_member_sha(self):
        path = self.data / "evidence/order176e-issue.json"
        raw = path.read_bytes()
        path.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
        with self.assertRaisesRegex(ValueError, "extracted member SHA differs"):
            accept.verify_transfer(self.controller, self.archive, self.identity)

    def test_wrong_count(self):
        self.ticket.write_bytes(accept.ap.raw(self.transfer | {"files_checked": self.transfer["files_checked"] + 1}))
        with self.assertRaisesRegex(ValueError, "receipt identity or count"):
            accept.verify_transfer(self.controller, self.archive, self.identity)

    def test_extra_file(self):
        (self.data / "hidden.txt").write_bytes(b"not in the transfer")
        with self.assertRaisesRegex(ValueError, "extracted file inventory"):
            accept.verify_transfer(self.controller, self.archive, self.identity)


if __name__ == "__main__":
    unittest.main()
