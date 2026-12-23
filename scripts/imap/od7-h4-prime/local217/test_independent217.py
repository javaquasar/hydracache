"""Independent fixtures and mutations for the §217 primary-event recount."""

import unittest

from independent217 import audit, decode, pace


START = 1_000_000_000
CUTOFF = 33_000_000_000
PERIOD = 2_000_000
GENERATIONS = (11, 22, 33)


def phase_fixture(closed_loop):
    rows = []
    for request_id in range(16_000):
        scheduled = START + PERIOD * request_id
        slot = request_id % 3
        if closed_loop:
            elapsed = PERIOD + (request_id == 15_999)
        else:
            elapsed = 300 if 15_850 <= request_id < 15_999 else 200
            if request_id in (1_005, 15_999):
                elapsed = PERIOD + (PERIOD // 2)
        rows.append({
            "id": request_id, "slot": slot, "owner_slot": slot,
            "connection_generation": GENERATIONS[slot], "outcome": "ok",
            "scheduled_ns": scheduled, "release_ns": scheduled, "permit_ns": scheduled,
            "sdk_start_ns": scheduled + 1, "reply_ns": scheduled + elapsed,
            "done_ns": scheduled + elapsed,
        })
    rows.sort(key=lambda row: row["done_ns"])
    windows = {
        "warmup_start_ns": START, "scored_start_ns": 3_000_000_000,
        "release_end_ns": CUTOFF, "drain_end_ns": rows[-1]["done_ns"],
    }
    return {
        "key": "128-inflight_1" if closed_loop else "4096-util_50",
        "rate": None if closed_loop else {"numerator": 500, "denominator": 1},
        "ladder_origin_ns": START,
        "windows": windows, "observed_windows": dict(windows), "attempts": rows,
        "stop_reason": None, "first_stop_ns": None, "issued": 16_000, "expected_count": 16_000,
    }


def refusal_fixture():
    phase = phase_fixture(closed_loop=False)
    first, refusal = phase["attempts"][:2]
    first.update(reply_ns=START + 7_000_000, done_ns=START + 7_000_000)
    refusal.update(reply_ns=START + 3_000_000, done_ns=START + 3_000_010,
                   outcome="read_refusal")
    for window in (phase["windows"], phase["observed_windows"]):
        window.update(scored_start_ns=None, release_end_ns=None, drain_end_ns=first["done_ns"])
    phase.update(stop_reason="read_refusal", first_stop_ns=START + 3_000_005,
                 issued=2, attempts=[refusal, first])
    return phase


class EventAuditTests(unittest.TestCase):
    def recount(self, phase):
        return audit(phase, generations=GENERATIONS, ladder_origin=START, round_robin_slots=True)

    def test_c1_last_start_and_half_open_cutoff(self):
        result = self.recount(phase_fixture(closed_loop=True))
        self.assertEqual((result["issued"], result["completed"], result["unresolved"]),
                         (16_000, 16_000, 0))
        self.assertEqual((result["warmup_starts"], result["scored_starts"]), (1_000, 15_000))
        self.assertEqual((result["rank"], result["diagnostic_p99_ns"]), (14_850, PERIOD))
        self.assertEqual((result["scored_replies_in_drain"], result["peak_active"]), (1, 1))
        self.assertFalse(result["reordered_completions"])

    def test_r8_permuted_completions_and_nontrivial_rank(self):
        result = self.recount(phase_fixture(closed_loop=False))
        self.assertEqual((result["warmup_starts"], result["scored_starts"]), (1_000, 15_000))
        self.assertEqual((result["rank"], result["diagnostic_p99_ns"]), (14_850, 300))
        self.assertEqual((result["scored_replies_in_drain"], result["peak_active"]), (1, 2))
        self.assertTrue(result["reordered_completions"])

    def test_r8_rate_binding_and_fractional_half_up(self):
        offset, _, _ = pace({"numerator": 1_024, "denominator": 1})
        self.assertEqual((offset(1), offset(2), offset(3)), (976_563, 1_953_125, 2_929_688))
        with self.assertRaisesRegex(ValueError, "rate_mismatch"):
            audit(phase_fixture(closed_loop=False), generations=GENERATIONS, expected_rate=(499, 1))

    def test_r8_slots_exact_cap_and_over_cap(self):
        self.assertEqual(pace({"numerator": 3_125, "denominator": 1})[1:], (100_000, 100_000))
        self.assertEqual(pace({"numerator": 3_126, "denominator": 1})[1:], (100_032, 100_032))

    def test_r8_rounded_slot_count_can_differ_from_nominal(self):
        _, rounded, nominal = pace({"numerator": 50_000_000_000_001, "denominator": 16_000_000_000})
        self.assertEqual((rounded, nominal), (100_000, 100_001))

    def test_drop_last_c1_even_if_counts_are_rewritten(self):
        phase = phase_fixture(closed_loop=True)
        phase["attempts"].pop()
        phase["issued"] = phase["expected_count"] = 15_999
        with self.assertRaisesRegex(ValueError, "c1_missing_last_start"):
            self.recount(phase)

    def test_drop_last_r8_even_if_counts_are_rewritten(self):
        phase = phase_fixture(closed_loop=False)
        phase["attempts"].pop()
        phase["issued"] = phase["expected_count"] = 15_999
        with self.assertRaisesRegex(ValueError, "r8_expected_count"):
            self.recount(phase)

    def test_r8_missed_permit_at_exact_next_due(self):
        phase = phase_fixture(closed_loop=False)
        row = phase["attempts"][99]
        for field in ("release_ns", "permit_ns", "sdk_start_ns", "reply_ns", "done_ns"):
            row[field] += PERIOD
        with self.assertRaisesRegex(ValueError, "missed_release"):
            self.recount(phase)

    def test_recorded_failure_and_missing_terminal_with_no_rank(self):
        phase = phase_fixture(closed_loop=False)
        phase["stop_reason"] = "timeout"
        terminal, unresolved = phase["attempts"][-2:]
        terminal["outcome"] = "timeout"
        terminal["done_ns"] = unresolved["permit_ns"] + 1
        phase["first_stop_ns"] = terminal["done_ns"]
        for field in ("reply_ns", "done_ns", "outcome"):
            unresolved[field] = None
        for field in ("windows", "observed_windows"):
            phase[field]["drain_end_ns"] = None
        result = self.recount(phase)
        self.assertEqual((result["status"], result["completed"], result["unresolved"]),
                         ("stopped", 15_999, 1))
        self.assertEqual(result["outcomes"], {"ok": 15_998, "timeout": 1})
        self.assertIsNone(result["diagnostic_p99_ns"])
        self.assertIsNone(result["rank"])

    def test_failed_c1_cannot_continue_issuing(self):
        phase = phase_fixture(closed_loop=True)
        phase["stop_reason"] = "timeout"
        phase["attempts"][10]["outcome"] = "timeout"
        phase["first_stop_ns"] = phase["attempts"][10]["done_ns"]
        with self.assertRaisesRegex(ValueError, "c1_started_after_failed_or_missing_terminal"):
            self.recount(phase)

    def test_reserved_permit_can_settle_without_sdk_after_stop(self):
        phase = phase_fixture(closed_loop=False)
        phase["stop_reason"] = "external_stop"
        phase["first_stop_ns"] = phase["attempts"][-1]["permit_ns"]
        for field in ("sdk_start_ns", "reply_ns", "outcome"):
            phase["attempts"][-1][field] = None
        result = self.recount(phase)
        self.assertEqual((result["completed"], result["unresolved"]), (16_000, 0))
        self.assertEqual(result["outcomes"], {"ok": 15_999, "not_started": 1})
        self.assertIsNone(result["diagnostic_p99_ns"])
        phase["stop_reason"] = None
        phase["first_stop_ns"] = None
        with self.assertRaisesRegex(ValueError, "terminal_outcome_missing"):
            self.recount(phase)

    def test_failed_r8_cannot_restart_issuing(self):
        phase = phase_fixture(closed_loop=False)
        phase["stop_reason"] = "timeout"
        phase["attempts"][10]["outcome"] = "timeout"
        phase["first_stop_ns"] = phase["attempts"][10]["done_ns"]
        with self.assertRaisesRegex(ValueError, "permit_after_stop"):
            self.recount(phase)

    def test_refusal_binds_stop_to_the_matching_reply_and_done(self):
        phase = refusal_fixture()
        refusal = phase["attempts"][0]
        for field in ("reply_ns", "done_ns"):
            with self.subTest(field=field):
                phase["first_stop_ns"] = refusal[field]
                result = self.recount(phase)
                self.assertEqual(result["first_stop_ns"], refusal[field])
                self.assertEqual(result["outcomes"], {"ok": 1, "read_refusal": 1})
                self.assertIsNone(result["diagnostic_p99_ns"])
        phase["first_stop_ns"] = refusal["reply_ns"] - 1
        with self.assertRaisesRegex(ValueError, "stop_outside_failure_interval"):
            self.recount(phase)
        phase["first_stop_ns"] = refusal["done_ns"] + 1
        with self.assertRaisesRegex(ValueError, "stop_after_failed_terminal"):
            self.recount(phase)
        phase["first_stop_ns"] = refusal["reply_ns"]
        phase["stop_reason"] = "wrong_value"
        with self.assertRaisesRegex(ValueError, "missing_failure_outcome"):
            self.recount(phase)

    def test_sdk_start_cannot_move_after_refusal(self):
        phase = refusal_fixture()
        first = phase["attempts"][1]
        self.assertEqual(first["id"], 0)
        first["sdk_start_ns"] = 1_005_000_000
        with self.assertRaisesRegex(ValueError, "sdk_start_after_stop"):
            self.recount(phase)

    def test_external_stop_allows_in_flight_failure_and_rejects_late_sdk_start(self):
        phase = refusal_fixture()
        refusal, first = phase["attempts"]
        phase["stop_reason"] = "external_stop"
        # Both SDK starts are timely. The refusal reply becomes visible later.
        phase["first_stop_ns"] = refusal["sdk_start_ns"]
        self.assertEqual(self.recount(phase)["stop_reason"], "external_stop")
        first["sdk_start_ns"] = phase["first_stop_ns"] + 1
        with self.assertRaisesRegex(ValueError, "sdk_start_after_stop"):
            self.recount(phase)

    def test_first_stop_field_is_required_and_only_set_for_a_stop(self):
        phase = refusal_fixture()
        del phase["first_stop_ns"]
        with self.assertRaisesRegex(ValueError, "phase_schema"):
            self.recount(phase)
        for value in (None, True, -1):
            with self.subTest(value=value):
                phase["first_stop_ns"] = value
                with self.assertRaisesRegex(ValueError, "first_stop_time"):
                    self.recount(phase)
        phase = phase_fixture(closed_loop=False)
        phase["first_stop_ns"] = START
        with self.assertRaisesRegex(ValueError, "first_stop_time"):
            self.recount(phase)

    def test_release_cannot_precede_observation_of_crossed_scored_boundary(self):
        phase = phase_fixture(closed_loop=False)
        phase["observed_windows"]["scored_start_ns"] += 1
        with self.assertRaisesRegex(ValueError, "unobserved_scored_release"):
            self.recount(phase)

    def test_substitutions(self):
        for field, value, reason in (
            ("id", 3, "attempt_id"),
            ("id", True, "attempt_id"),
            ("id", 16_002, "id_gap"),
            ("connection_generation", 22, "attempt_generation"),
            ("owner_slot", 1, "attempt_owner"),
            ("reply_ns", START, "attempt_time_order"),
            ("done_ns", None, "unresolved_outcome"),
            ("outcome", "timeout", "unreported_stop"),
            ("scheduled_ns", START - 1, "schedule"),
        ):
            with self.subTest(field=field, value=value):
                phase = phase_fixture(closed_loop=False)
                phase["attempts"][0][field] = value
                with self.assertRaisesRegex(ValueError, reason):
                    self.recount(phase)

    def test_cannot_substitute_boundary_or_drain(self):
        phase = phase_fixture(closed_loop=False)
        phase["observed_windows"]["scored_start_ns"] -= 1
        with self.assertRaisesRegex(ValueError, "boundary_order"):
            self.recount(phase)
        phase["observed_windows"]["scored_start_ns"] += 1
        phase["windows"]["drain_end_ns"] = CUTOFF
        phase["observed_windows"]["drain_end_ns"] = CUTOFF
        with self.assertRaisesRegex(ValueError, "attempt_after_drain"):
            self.recount(phase)

    def test_reject_duplicate_and_nonfinite_fields(self):
        with self.assertRaisesRegex(ValueError, "duplicate_json_field"):
            decode(b'{"attempts":[],"attempts":[]}')
        with self.assertRaisesRegex(ValueError, "nonfinite_json_number"):
            decode(b'{"permit_ns":NaN}')


if __name__ == "__main__":
    unittest.main()
