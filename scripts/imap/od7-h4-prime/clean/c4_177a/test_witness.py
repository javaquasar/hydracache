import copy
import unittest

from c4_177a import witness as w

ROOT = w.matrix.SECTION / "section-177/functional-01"


class WitnessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.row = w.matrix.roster()[0]
        cls.source = ROOT / cls.row.attempt_id
        cls.reference = w.make_model(cls.row, cls.source)

    def setUp(self):
        self.model = copy.deepcopy(self.reference)

    def verify(self):
        return w.verify(self.row, self.source, self.model)

    def test_all_twelve_positions(self):
        for row in w.matrix.roster():
            with self.subTest(row=row.attempt_id):
                source = ROOT / row.attempt_id
                r = w.verify(row, source, w.make_model(row, source))
                self.assertEqual((r["placement_intervals"], r["network_windows"]), (2*len(row.order), len(row.order)))
                self.assertTrue(r["passed"] and r["model_only"])
                self.assertFalse(r["stand_issue_allowed"] or r["r9_measurement"])

    def test_s2_pin_changes(self):
        self.model["identity"]["s2_pins"]["od7-s2.json"] = "0"*64
        with self.assertRaisesRegex(ValueError, "S2 identity"):
            self.verify()

    def test_cpu_placement_disappears(self):
        self.model["placement"].pop()
        with self.assertRaisesRegex(ValueError, "CPU placement"):
            self.verify()

    def test_cpu_mask_moves(self):
        self.model["placement"][0]["reactor_threads"][0]["cpus"] = [4]
        with self.assertRaisesRegex(ValueError, "CPU placement"):
            self.verify()

    def test_namespace_reused(self):
        ns = self.model["network"]["namespace"]
        ns["private_inode"] = ns["host_inode"]
        with self.assertRaisesRegex(ValueError, "private network namespace"):
            self.verify()

    def test_five_directions(self):
        self.model["network"]["directions"] = w.direction_config()[:-1]
        with self.assertRaisesRegex(ValueError, "six directed"):
            self.verify()

    def test_wrong_nominal_rtt(self):
        self.model["network"]["effective_rtt_ns"] += 1
        with self.assertRaisesRegex(ValueError, "nominal RTT"):
            self.verify()

    def test_config_present_without_active_traffic(self):
        window = self.model["network"]["windows"][1]
        window["after"] = copy.deepcopy(window["before"])
        with self.assertRaisesRegex(ValueError, "advancement"):
            self.verify()

    def test_traffic_from_drain(self):
        window = self.model["network"]["windows"][-1]
        window["after_ns"] = self.model["identity"]["phases"][-1]["end_ns"] + 1
        with self.assertRaisesRegex(ValueError, "same measurement window"):
            self.verify()

    def test_r9_remains_separate(self):
        self.model["network"]["r9_measurement"] = True
        with self.assertRaisesRegex(ValueError, "R9"):
            self.verify()

    def test_exact_space_boundary(self):
        self.assertTrue(self.verify()["passed"])

    def test_space_short_one_byte_before_issue(self):
        self.model["storage"]["observed"][0]["free_bytes"] -= 1
        with self.assertRaisesRegex(ValueError, "pre_issue: space below"):
            self.verify()

    def test_space_short_one_byte_at_drain(self):
        self.model["storage"]["observed"][-1]["free_bytes"] -= 1
        with self.assertRaisesRegex(ValueError, "measurement: space below"):
            self.verify()

    def test_space_interval_missing(self):
        self.model["storage"]["observed"].pop()
        with self.assertRaisesRegex(ValueError, "space coverage gap"):
            self.verify()

    def test_forecast_primary_sizes_and_colocation(self):
        r = w.forecast(ROOT)
        strengths = r["per_position"]["components"]
        self.assertEqual((r["factor"], r["short_all_gets"], r["full_all_gets"]), (24, 5180, 106496))
        self.assertEqual(len(r["short_attempts"]), 4)
        for sample in r["short_attempts"]:
            source = ROOT / sample["attempt_id"]
            self.assertEqual(sum(f.stat().st_size for f in source.rglob("*") if f.is_file()),
                             sample["journal_bytes"] + sample["capture_bytes"])
        self.assertEqual(r["per_position"]["required_bytes"], sum(strengths.values()) + 64*(1 << 20))
        self.assertEqual(r["retained_series"]["required_bytes"], r["per_position"]["required_bytes"] +
                         7*(strengths["journal"] + strengths["export"]))
        volumes = dict(journal="j", drain="j", export="e", scratch="t")
        separate = w.budget(strengths, volumes)["required_by_volume"]
        self.assertEqual(separate["j"], strengths["journal"] + strengths["drain"] + w.FLOOR)

    def test_forecast_one_byte_below_threshold_by_volume(self):
        forecast = w.forecast(ROOT, dict(journal="j", drain="j", export="e", scratch="t"))["per_position"]
        phases = self.model["identity"]["phases"]
        storage = self.model["storage"]
        storage["budget"] = forecast
        required = forecast["required_by_volume"]
        storage["observed"] = [dict(interval=label, start_ns=start, end_ns=end,
                                    volume=volume, free_bytes=size)
                               for label, start, end in w.storage_intervals(phases)
                               for volume, size in required.items()]
        self.assertTrue(self.verify()["passed"])
        for volume in required:
            with self.subTest(volume=volume):
                record = next(r for r in reversed(storage["observed"]) if r["volume"] == volume)
                record["free_bytes"] -= 1
                with self.assertRaisesRegex(ValueError, "space below"):
                    self.verify()
                record["free_bytes"] += 1
