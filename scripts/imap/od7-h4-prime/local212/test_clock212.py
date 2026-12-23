import unittest
from fractions import Fraction

import clock212 as clock


class ClockCycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.registration = clock.example_registration()
        cls.receipt = clock.model(cls.registration)
        cls.result = clock.verify(cls.receipt, cls.registration)
        cls.by_label = {row["label"]: row for row in cls.receipt["events"]}

    def stopped(self, label, fault, reason, slots=None):
        receipt = clock.model(self.registration, {label: fault})
        result = clock.verify(receipt, self.registration)
        self.assertEqual((result["status"], result["reason"]), ("stopped", reason))
        self.assertFalse(result["publishable"])
        if slots is not None:
            self.assertEqual(result["capacity"]["per_direction"], [slots] * 6)
        return receipt, result

    def mutate(self, container, key, value, reason):
        previous = container[key]
        try:
            container[key] = value
            with self.assertRaisesRegex(ValueError, reason):
                clock.verify(self.receipt, self.registration)
        finally:
            container[key] = previous

    def test_complete_cycle_fresh_ladders_and_canonical_background(self):
        self.assertEqual(self.result["status"], "complete")
        self.assertFalse(self.result["publishable"])
        self.assertFalse(self.result["release_eligible"])
        self.assertEqual(tuple(self.result["cells"]), clock.KEYS)
        self.assertEqual(self.result["capacity"], {"per_direction": [24] * 6, "limit": 32})
        self.assertEqual(self.by_label["journal"]["body"]["method"], "sync_data")
        for label in ("read-128", "read-4096", "write-128"):
            self.assertLess(self.by_label["ladder/" + label]["end_ns"],
                            self.by_label["idle/measurement"]["start_ns"])
        canonical = self.by_label[clock.CANONICAL + "/background"]
        rows = canonical["body"]["attempts"]
        self.assertEqual((len(rows), rows[1][1] - rows[0][1]), (16_000, 2_000_000))
        order = [event for event in self.receipt["events"] if event["label"].endswith("/measurement")]
        self.assertEqual([event["label"].split("/")[0] for event in order], list(clock.LABELS))
        previous_end = 0
        for event in self.receipt["events"]:
            self.assertLessEqual(previous_end, event["start_ns"])
            self.assertEqual(event["before"], event["after"])
            previous_end = event["observed_ns"]

    def test_get_is_separate_and_background_has_exact_overlap(self):
        successes = [15_000, 18_000, 28_800, 15_000, 15_000, 24_000]
        for key, successful in zip(clock.KEYS, successes, strict=True):
            with self.subTest(key=key):
                label = "read-" + key
                cell = self.result["cells"][key]
                get, loaded = cell["get"], cell["r9_loaded"]
                self.assertEqual(get["successful"], successful)
                self.assertEqual(get["p99_ns"], 100000 if key.endswith("inflight_1") else 100001)
                self.assertLessEqual(cell["drained_ns"], self.by_label[label + "/preflight"]["start_ns"])
                self.assertEqual(get["drained_elapsed_ns"], clock.WINDOW + 1)
                self.assertEqual(loaded["p99_ns"], 1_200_000)
                self.assertEqual(loaded["direction_counts"], [1667] * 6)
                self.assertEqual(loaded["first_ns"] - loaded["clock_start_ns"], clock.FIRST)
                self.assertEqual(loaded["last_ns"] - loaded["clock_start_ns"],
                                 27_502_500_000 + 1_200_000)
                self.assertEqual(self.by_label[label + "/measurement"]["end_ns"],
                                 self.by_label[label + "/background"]["start_ns"])
                if key.endswith("inflight_1"):
                    off = self.by_label[label + "/c1_control"]["body"]
                    self.assertIsNot(off["attempts"], self.by_label[label + "/get"]["body"]["attempts"])
                    for left, right in zip(off["attempts"], off["attempts"][1:]):
                        self.assertEqual(left[4], right[1])

    def test_capacity_including_incomplete_phases_and_separate_cost(self):
        self.assertEqual(clock.reservation(10, 2)["per_direction"], [32] * 6)
        self.assertEqual(clock.reservation(13)["per_direction"], [39] * 6)
        self.assertEqual(clock.reservation(14)["per_direction"], [42] * 6)
        self.assertEqual(clock.cost_reservation(["U", "A", "P", "P"])["per_direction"], [6] * 6)
        with self.assertRaisesRegex(ValueError, "separate_cost"):
            clock.model(clock.example_registration(scope="cost"))
        with self.assertRaisesRegex(ValueError, "pilot_profile"):
            clock.model(clock.example_registration(rtt_us=500))
        self.assertEqual(clock.slot_counts(Fraction(3125)), (100_000, 100_000))
        self.assertEqual(clock.slot_counts(Fraction(3_125_000_000_001, 1_000_000_000)),
                         (100_001, 100_000))
        self.assertEqual(clock.slot_counts(Fraction(3125001, 1000)), (100_001, 100_001))
        self.stopped("ladder/write-128", "background_capacity", "background_capacity", 0)
        self.stopped("ladder/read-4096", "background_capacity", "background_capacity", 0)

    def test_registration_duration_and_boundary_generation(self):
        short = clock.example_registration(expires_ns=121 * clock.SECOND)
        receipt = clock.model(short)
        self.assertEqual(receipt["events"], [])
        self.assertEqual(clock.verify(receipt, short)["reason"], "registration_too_short")
        self.stopped("idle/warmup", "expired", "registration_expired", 2)
        self.stopped("idle/warmup", "generation_change", "r11_after", 2)
        self.stopped("idle/warmup", "r11_before", "r11_before", 1)
        bad = clock.example_registration()
        bad["r11"]["leader"] = bad["roster"][0]["node_id"]
        with self.assertRaisesRegex(ValueError, "r11_topology"):
            clock.model(bad)

    def test_rpc_deadline_release_interval_and_distinct_stops(self):
        receipt, _ = self.stopped("idle/measurement", "direction_busy", "direction_busy", 3)
        body = receipt["events"][-1]["body"]
        self.assertEqual(len(body["probes"]), 6)
        self.assertEqual(body["refusal"][1] - body["probes"][0][4], clock.ROUND)
        self.assertEqual(body["probes"][0][5] - body["probes"][0][4], clock.ROUND + 1)
        receipt, _ = self.stopped("idle/measurement", "missed_round", "missed_round", 3)
        self.assertEqual(len(receipt["events"][-1]["body"]["probes"]), 1)
        receipt, _ = self.stopped("idle/measurement", "rpc_timeout", "rpc_timeout", 3)
        last = receipt["events"][-1]["body"]["probes"][-1]
        self.assertEqual(last[5] - last[4], clock.RPC)

    def test_disable_after_final_reply_withholds_r9(self):
        receipt, _ = self.stopped("idle/measurement", "disabled_after_last", "disabled", 3)
        body = receipt["events"][-1]["body"]
        self.assertEqual(len(body["probes"]), 10_002)
        self.assertLess(body["probes"][-1][5], body["refusal"][1])

    def test_idle_floor_and_completed_but_delayed_send(self):
        self.stopped("idle/measurement", "below_idle_floor", "r9_idle_floor", 3)
        measured = self.by_label["idle/measurement"]
        probes, refusal = clock.make_probes("measurement", 3, measured["start_ns"], False, "late")
        body = dict(measured["body"], probes=probes, refusal=refusal)
        result, reason = clock.read_probes(body, "measurement", 3, measured["start_ns"],
                                           measured["end_ns"], False, 200)
        self.assertIsNone(reason)
        self.assertEqual((result["lateness_max_ns"], result["p99_ns"]), (1, 1_200_000))

    def test_background_faults_drain_only_admitted_prefix(self):
        for fault in ("get_refusal", "r8_late"):
            with self.subTest(fault=fault):
                receipt, result = self.stopped(clock.CANONICAL + "/background", fault,
                                               "background_stopped", 4)
                prefix = receipt["events"][-1]
                self.assertEqual(prefix["label"], clock.CANONICAL + "/background_prefix")
                self.assertTrue(all(row[2] < prefix["end_ns"] for row in prefix["body"]["attempts"]))
                self.assertIsNone(result["r9_canonical"])
        receipt, _ = self.stopped(clock.CANONICAL + "/measurement", "missed_round", "missed_round", 6)
        self.assertTrue(receipt["events"][-1]["label"].endswith("/background_prefix"))

    def test_stopped_get_preserves_prior_cells_and_kill_is_not_drain(self):
        label = "read-128-util_50/get"
        for fault, reason in (("lost_drain", "missing_drain"), ("killed", "killed_with_data")):
            with self.subTest(fault=fault):
                receipt, result = self.stopped(label, fault, reason, 9)
                self.assertEqual(tuple(result["cells"]), ("128-inflight_1",))
                self.assertIsNone(receipt["events"][-1]["body"]["drain"]["verified_terminal"])
                receipt["events"].append("end")
                with self.assertRaisesRegex(ValueError, "receipts_after_stop"):
                    clock.verify(receipt, self.registration)

    def test_scored_get_keeps_reply_at_boundary_and_in_drain(self):
        label = "read-128-util_50/get"
        baseline = self.result["cells"]["128-util_50"]["get"]
        for fault, late_by in (("get_reply_at_boundary", 0), ("get_reply_during_drain", clock.SECOND)):
            with self.subTest(fault=fault):
                receipt = clock.model(self.registration, {label: fault})
                result = clock.verify(receipt, self.registration)
                self.assertEqual(result["status"], "complete")
                cell = result["cells"]["128-util_50"]
                get = cell["get"]
                events = {event["label"]: event for event in receipt["events"]}
                last = events[label]["body"]["attempts"][-1]
                self.assertLess(last[1], cell["end_ns"])
                self.assertEqual(last[3], cell["end_ns"] + late_by)
                self.assertEqual(get["successful"], baseline["successful"])
                self.assertEqual(get["full"]["completed"], baseline["full"]["completed"] - 1)
                self.assertEqual(get["drain_count"], baseline["drain_count"] + 1)
                self.assertEqual(cell["drained_ns"], last[4] + 1)
                self.assertEqual(events["read-128-util_50/preflight"]["start_ns"], cell["drained_ns"])

    def test_get_draining_until_expiry_withholds_the_cell(self):
        label = "read-128-util_50/get"
        receipt, result = self.stopped(label, "get_drain_at_expiry", "registration_expired", 9)
        event = receipt["events"][-1]
        self.assertEqual(event["label"], label)
        self.assertEqual(event["observed_ns"], self.registration["expires_ns"])
        self.assertEqual(event["body"]["drain"]["result"], 0)
        self.assertEqual(tuple(result["cells"]), ("128-inflight_1",))

    def test_background_backlog_limit_applies_to_each_fifth(self):
        original = self.by_label[clock.CANONICAL + "/background"]["body"]
        start = self.by_label[clock.CANONICAL + "/preflight"]["start_ns"]
        probes = self.result["r9_canonical"]
        first, last = probes["first_ns"], probes["last_ns"]
        cut = first + (last - first) // 5
        indices = [i for i, op in enumerate(original["attempts"]) if op[4] < cut]
        for growth in (4, 5):
            with self.subTest(growth=growth):
                attempts = [row.copy() for row in original["attempts"]]
                for i in indices[-growth:]:
                    attempts[i][4] = cut + 1
                body = dict(original, attempts=attempts)
                summary, failure = clock.read_load(body, start, 500, False, clock.CANONICAL,
                                                   "owner", probes)
                if growth == 4:
                    self.assertIsNone(failure)
                    span, first_fifth, second_fifth = summary["overlap"][:3]
                    self.assertEqual(span["active_end"] - span["active_start"], 0)
                    self.assertEqual(first_fifth["active_end"] - first_fifth["active_start"], 4)
                    self.assertEqual(second_fifth["active_end"] - second_fifth["active_start"], -4)
                else:
                    self.assertEqual(failure, "background_overlap")

    def test_r9_receipts_reject_wire_timestamp_or_phase_substitution(self):
        body = self.by_label["idle/measurement"]["body"]
        self.mutate(body, "run", 2, "r9_scope")
        self.mutate(body, "endpoint", "/capabilities", "r9_authenticated_members")
        self.mutate(body["probes"][0], 0, False, "r9_id_direction")
        self.mutate(body["probes"][0], 6, "00" * 64, "r9_request")
        self.mutate(body["probes"][0], 7, "00" * 64, "r9_response")
        self.mutate(body["probes"][6], 4, body["probes"][6][3] + clock.ROUND, "r9_time")

    def test_ledger_rejects_source_time_control_and_drain_substitution(self):
        get = self.by_label["read-128-util_50/get"]
        self.mutate(get, "binding_sha256", "0" * 64, "cycle_receipt_binding")
        self.mutate(get["body"], "timer", "relative_sleep", "get_source_profile")
        self.mutate(get["body"], "route", "non_owner", "get_source_profile")
        self.mutate(get["body"]["attempts"][3], 0, 2, "get_id_clock")
        self.mutate(get["body"]["drain"], "verified_terminal", 0, "drain_outcomes")
        off = self.by_label["read-128-inflight_1/c1_control"]
        self.mutate(off["body"]["attempts"][1], 1, off["start_ns"], "get_id_clock")
        foreign = clock.example_registration(registration_sha256="a" * 64)
        with self.assertRaisesRegex(ValueError, "cycle_registration"):
            clock.verify(self.receipt, foreign)

    def test_slice_limits_and_ladder_stop(self):
        times = ([0, 10, 20], [1, 11, 21])
        self.assertFalse(clock.slice_load(times, 3, 10, None, 1)[1])
        self.assertTrue(clock.slice_load(times, 0, 30, Fraction(clock.SECOND, 9), 3)[1])
        self.assertFalse(clock.slice_load(times, 0, 30, Fraction(clock.SECOND, 8), 3)[1])
        self.stopped("ladder/read-128", "ladder_first", "ladder_failure", 0)
        first = self.by_label["ladder/read-128"]
        self.mutate(first["body"][2], 3, 12600, "ladder_ended_early")
        self.stopped("ladder/read-128", "ladder_refusal", "ladder_failure", 0)
        self.stopped("journal", "journal_lost", "journal_evidence", 0)


if __name__ == "__main__":
    unittest.main()
