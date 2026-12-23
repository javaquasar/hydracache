"""Positive historical replays and negative controls for the independent §175 reader."""
import json
from pathlib import Path
import unittest

import independent as ind
import controller as ctl

ROOT = Path(__file__).resolve().parents[5]
BASE = ROOT / "target/od7-pipeline-075/section-161"


def read(path):
    return json.loads(path.read_bytes())


def fixture(number):
    folder = BASE / "raa-01-p/attempts" / f"aa-b-linux-{number}"
    return folder, read(folder / "passport.json")["attempt"]


class Independent(unittest.TestCase):
    def test_all_legacy_unmarked_rounds(self):
        for number in range(1, 5):
            with self.subTest(round=number):
                folder, spec = fixture(number)
                receipt = read(folder / "archive/verified-transfer.json")
                published = read(folder / "analysis.json")
                evidence = ind.verify(folder, spec, expected_archive_sha256=receipt["archive_sha256"],
                                      expected_export_sha256=receipt["manifest_sha256"],
                                      expected_manifest_sha256=published["manifest_sha256"])
                for pop in ctl.POPS:
                    for clock in ctl.CLOCKS:
                        p = published["six_p99"][pop][clock]
                        for ar in ctl.ARMS:
                            self.assertEqual(evidence["ranks"][ar][pop][clock], p[f"{ar.lower()}_p99_ns"])
                            self.assertEqual(evidence["rank_denominators"][ar][pop], p["count_per_arm"])
                self.assertEqual(evidence["cpu"], published["cpu_ticks_by_process"])
                self.assertIsNone(evidence["record"])

    def test_c1_unmarked_phase_and_inclusive_pauses(self):
        scope = BASE / "rplain-01-p/attempts/plain-b-c1-both-1-p/archive/data/evidence"
        values = []
        for i in [0, 3, 5, 6]:
            block = read(scope / f"block-{i:03}.json")
            self.assertEqual(block["arm"], "A")
            rows, pace, drain = ind.extract_window(block["measurement"], 16384, "c1")
            self.assertIsNone(pace)
            self.assertGreaterEqual(drain, 0)
            values.extend(x[2] for x in rows)
        self.assertEqual(len(values), 65536)
        self.assertEqual(sum(r >= 25_000_000 for r in values), 25)
        self.assertEqual(sum(r >= 40_000_000 for r in values), 25)
        self.assertEqual(ind.nearest(values, 9999, 10000), 41087412)

    def test_archive_sha_mismatch(self):
        folder, spec = fixture(1)
        with self.assertRaisesRegex(ValueError, "archive SHA-256"):
            ind.verify(folder, spec, expected_archive_sha256="0" * 64)

    def test_external_manifest_pin_mismatch(self):
        folder, spec = fixture(1)
        p = read(folder / "archive/verified-transfer.json")
        with self.assertRaisesRegex(ValueError, "external manifest pin"):
            ind.verify(folder, spec, expected_archive_sha256=p["archive_sha256"],
                       expected_manifest_sha256="0" * 64)

    def test_wrong_id_and_marks(self):
        folder, spec = fixture(1)
        data = read(folder / "archive/data/evidence/block-000.json")["measurement"]
        data["phase"]["attempts"][7]["id"] = 6
        with self.assertRaisesRegex(ValueError, "invalid GET for ID 7"):
            ind.extract_window(data, spec["operations_per_block"], "linux")
        data["phase"]["attempts"][7]["id"] = 7
        data["transport"] = {}
        with self.assertRaisesRegex(ValueError, "unexpected SDK observations"):
            ind.extract_window(data, spec["operations_per_block"], "linux")

    def test_phase_global_slots_and_calibration(self):
        _, old = fixture(1)
        p = ctl.make_plan("stage-175", "1"*64, "2"*64, {"evidence.json": "3"*64}, "4"*64)
        for stage, domain in (("aa", range(16)), ("policy_comparison", range(16, 24))):
            for slot in domain:
                with self.subTest(stage=stage, slot=slot):
                    row = p["slots"][slot]
                    spec = dict(old, scope=p["scope"] + ("-aa" if stage=="aa" else "-be"), stage=stage,
                                slot=slot, attempt_id=row["attempt_id"], protocol_sha256=p["protocol_sha256"],
                                build_receipt_sha256=p["build_sha256"], quickack_variant=row["policy"],
                                arm_a=row["arm_a"], arm_b=row["arm_b"], operations_per_block=row["ops"],
                                order=row["order"])
                    self.assertEqual(ind.verify_spec(spec, p, slot), row["mode"])
                    with self.assertRaisesRegex(ValueError, "slot"):
                        ind.verify_spec(spec, p, (slot + 1) % 24)
        cal = dict(old, stage="calibration", order="ABBA", warmup_operations=271, operations_per_block=1024)
        self.assertEqual(ind.verify_spec(cal, None, None), "linux")
        with self.assertRaisesRegex(ValueError, "unexpected calibration"):
            ind.verify_spec(cal, p, 0)
        with self.assertRaisesRegex(ValueError, "unexpected calibration"):
            ind.verify_spec(dict(cal, operations_per_block=12288), None, None)

    def test_duplicate_json_and_rank_boundary(self):
        with self.assertRaisesRegex(ValueError, "duplicate JSON"):
            ind.decode(b'{"x":1,"x":2}')
        self.assertEqual(ind.nearest(range(1, 49153), 99, 100), 48661)
        self.assertEqual(ind.nearest(range(1, 65537), 9999, 10000), 65530)


if __name__ == "__main__":
    unittest.main()