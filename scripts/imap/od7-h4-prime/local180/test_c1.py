"""C1 §180 regression tests using only the deterministic executor and exports."""

import gzip
from hashlib import sha256
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

import c1_contract as c
import c1_replay
import c1_run


ROOT = c.REPO / "target/od7-pipeline-075/section-180/c1"


def rewrite(path, value):
    path.write_bytes(c.canonical(value))


class C1Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ROOT.mkdir(parents=True, exist_ok=True)
        cls.scratch = TemporaryDirectory(prefix="c1-unit-", dir=ROOT)
        cls.root = Path(cls.scratch.name)
        cls.initial = cls.root / "source"
        c1_run.run(cls.initial, c.config(), "between-phases")

    @classmethod
    def tearDownClass(cls):
        cls.scratch.cleanup()

    def copy(self, label):
        return Path(shutil.copytree(self.initial, self.root / label))

    def edit_phase(self, label, update):
        directory = self.copy(label)
        path = directory / "phase-000.json"
        receipt = c.read(path)
        update(receipt)
        rewrite(path, receipt)
        return directory

    def edit_rows(self, label, update):
        directory = self.copy(label)
        metadata = directory / "phase-000.json"
        data_file = directory / "phase-000.bin.gz"
        raw = update(gzip.decompress(data_file.read_bytes()))
        packed = gzip.compress(raw, mtime=0)
        data_file.write_bytes(packed)
        receipt = c.read(metadata)
        receipt.update(raw_bytes=len(raw), raw_sha256=sha256(raw).hexdigest(),
                       bytes=len(packed), compressed_sha256=sha256(packed).hexdigest())
        rewrite(metadata, receipt)
        return directory

    def edit_first_row(self, label, index, changed):
        def update(raw):
            fields = list(c.ROW.unpack_from(raw))
            fields[index] = changed
            return c.ROW.pack(*fields) + raw[c.ROW.size:]
        return self.edit_rows(label, update)

    def test_registration_rejects_128_c4_and_hidden_tracing_before_export(self):
        for change in ({"payload_bytes": 128}, {"generator": "c4", "limit": 4},
                       {"marked": True}, {"sensors": "on"}, {"limit": True},
                       {"policy_settings": {"B": "disabled", "E": "disabled"}}):
            with self.subTest(change=change):
                output = self.root / "must-not-exist"
                with self.assertRaisesRegex(ValueError, "incompatible C1"):
                    c1_run.run(output, c.config() | change)
                self.assertFalse(output.exists())

    def test_transition_failure_keeps_warmup_and_all_other_ids_unissued(self):
        outcome = c1_replay.replay(self.initial)
        self.assertEqual((outcome["phases"], outcome["warmup_rows"], outcome["measurement_rows"]),
                         (1, 271, 0))
        self.assertEqual(outcome["unissued_rows"], 1681257)
        self.assertEqual(outcome["stop"], "between-phases")
        self.assertFalse((self.initial / "phase-001.bin.gz").exists())
        self.assertEqual(outcome["contrasts"], [])

    def test_request_refusal_is_kept_with_no_early_stop_replacement(self):
        directory = self.root / "refused"
        c1_run.run(directory, c.config(), "request-refusal")
        outcome = c1_replay.replay(directory)
        self.assertEqual((outcome["warmup_rows"], outcome["measurement_rows"], outcome["refused_rows"]),
                         (271, 8, 1))
        self.assertEqual(outcome["stop"], "request-refusal")
        self.assertEqual(outcome["unissued_rows"], 1681249)
        self.assertEqual(c.read(directory / "phase-001.json")["unissued"], 1016)

    def test_export_detects_bad_digest_and_truncation_even_after_resealing(self):
        directory = self.edit_phase("hash", lambda row: row.update(compressed_sha256="0" * 64))
        with self.assertRaisesRegex(ValueError, "compressed export integrity"):
            c1_replay.replay(directory)
        directory = self.edit_rows("truncated", lambda raw: raw[:-1])
        with self.assertRaisesRegex(ValueError, "truncated binary phase"):
            c1_replay.replay(directory)
        directory = self.edit_rows("missing-final", lambda raw: raw[:-c.ROW.size])
        with self.assertRaisesRegex(ValueError, "incomplete plan without refusal"):
            c1_replay.replay(directory)

    def test_row_binding_rejects_id_generation_clock_and_wrong_value(self):
        for n, value, error in ((0, 1, "lost, duplicated or misplaced GET"),
                                (5, 0, "GET generation drift"),
                                (7, 1, "C1 clock or inflight order"),
                                (11, 128, "GET outcome or Value differs"),
                                (12, bytes(32), "GET outcome or Value differs")):
            with self.subTest(n=n):
                directory = self.edit_first_row(f"row-{n}", n, value)
                with self.assertRaisesRegex(ValueError, error):
                    c1_replay.replay(directory)

    def test_phase_rejects_schedule_sdk_c4_map_and_protected_reserve(self):
        for label, fn, error in (
            ("schedule", lambda row: row["phase_contract"].update(schedule_sha256="0" * 64), "phase binding"),
            ("sdk", lambda row: row.update(sdk="c4"), "phase binding"),
            ("c4", lambda row: row.update(limit=4), "phase binding"),
            ("map", lambda row: row["placement"]["after"].update(leader=0), "phase binding"),
            ("reserve", lambda row: row["reserve"].update(free_before=c.FLOOR), "protected reserve"),
        ):
            with self.subTest(label=label):
                directory = self.edit_phase(label, fn)
                with self.assertRaisesRegex(ValueError, error):
                    c1_replay.replay(directory)

    def test_premature_effect_and_unsigned_extra_files_are_rejected(self):
        directory = self.copy("premature")
        path = directory / "result.json"
        body = c.read(path)
        body["contrasts"] = [{"e_minus_b_ns": -10}]
        rewrite(path, body)
        with self.assertRaisesRegex(ValueError, "controller result differs"):
            c1_replay.replay(directory)
        directory = self.copy("extra")
        (directory / "phase-001.bin.gz").touch()
        with self.assertRaisesRegex(ValueError, "unregistered extra artifacts"):
            c1_replay.replay(directory)

    def test_forecast_drain_and_five_percent_boundaries(self):
        prior = c.source()[0]
        self.assertTrue(prior.gate(1_000_000, 1_050_000))
        self.assertFalse(prior.gate(1_000_000, 1_050_001))
        directory = self.root / "forecast"
        c1_run.run(directory, c.config(), "forecast")
        outcome = c1_replay.replay(directory)
        self.assertEqual(outcome["phases"], 16)
        self.assertEqual(outcome["stop"], "forecast: time or drain forecast")
        self.assertEqual(outcome["aa"], [])
        self.assertEqual(outcome["contrasts"], [])

    def test_reserve_stop_keeps_measurement_unissued_without_reducing_actual_space(self):
        directory = self.root / "reserve-stop"
        c1_run.run(directory, c.config(), "reserve")
        outcome = c1_replay.replay(directory)
        stop = c.read(directory / "stop.json")
        self.assertEqual((outcome["stop"], outcome["phases"], outcome["warmup_rows"]), ("reserve", 1, 271))
        self.assertTrue(stop["storage"]["synthetic"])
        self.assertGreaterEqual(stop["storage"]["actual"]["free_before"], c.FLOOR + c.MAX_PHASE_BYTES)
        self.assertEqual(stop["storage"]["evaluated"]["free_before"], c.FLOOR)
        self.assertFalse((directory / "phase-001.json").exists())

    def test_aa_failure_leaves_same_policy_and_effect_unissued(self):
        directory = self.root / "aa-stop"
        c1_run.run(directory, c.config(), "aa")
        outcome = c1_replay.replay(directory)
        self.assertEqual(outcome["aa_passes"], {"B": 0, "E": 4})
        self.assertEqual((outcome["phases"], len(outcome["aa"])), (96, 30))
        self.assertTrue(any(not row["passed"] for row in outcome["aa"]))
        self.assertEqual(outcome["contrasts"], [])
        self.assertTrue(all(state == "unissued" for name, state in outcome["position_states"].items()
                            if "-pair-" in name or name.endswith(("-aa-2-B", "-aa-3-B", "-aa-4-B"))))

    def test_calibration_takes_worst_phase_for_every_resource(self):
        baseline = {"temp": c.MIB, "persistent": 2 * c.MIB, "free": 384 * c.MIB,
                    "mem": 1536 * c.MIB}
        observations = [baseline, dict(baseline, free=baseline["free"] - 1),
                        dict(baseline, persistent=baseline["persistent"] + 1),
                        dict(baseline, temp=baseline["temp"] + 1, mem=baseline["mem"] - 1)]
        receipts = [{"raw_bytes": 81, "ended_ns": i + 1, "drain_ns": 1, "model_resources": row}
                    for i, row in enumerate(observations)]
        position = c.source()[1][1]
        summary = c1_run.calibration(position, receipts)
        self.assertEqual({key: summary[key] for key in baseline}, {
            "temp": c.MIB + 1, "persistent": 2 * c.MIB + 1,
            "free": 384 * c.MIB - 1, "mem": 1536 * c.MIB - 1,
        })
        receipts[0] = dict(receipts[0], model_resources=dict(baseline, temp=True))
        with self.assertRaisesRegex(ValueError, "calibration resources"):
            c1_run.calibration(position, receipts)

    def test_one_missing_byte_in_last_calibration_stops_before_aa_and_effect(self):
        directory = self.root / "last-phase-forecast-free"
        controller = c1_run.run(directory, c.config(), "forecast-free")
        observed = [c.read(directory / c.phase_file(i, "json"))["model_resources"]["free"]
                    for i in range(16)]
        self.assertEqual(observed, [384 * c.MIB] * 15 + [384 * c.MIB - 1])
        self.assertFalse((directory / c.phase_file(16, "json")).exists())
        reader = c1_replay.replay(directory)
        for result in (controller, reader):
            self.assertEqual(result["phases"], 16)
            self.assertEqual(result["stop"], "forecast: persistent plus drain and floor")
            self.assertIsNone(result["forecast"])
            self.assertEqual(result["aa"], [])
            self.assertEqual(result["contrasts"], [])
            self.assertEqual(result["unissued_rows"], 1671168)
            self.assertTrue(all(state == "unissued" for name, state in result["position_states"].items()
                                if "-aa-" in name or "-pair-" in name))


if __name__ == "__main__":
    unittest.main()
