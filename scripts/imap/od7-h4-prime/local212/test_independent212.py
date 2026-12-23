"""Offline independent checks using only the controller's model as the fixture."""

from contextlib import contextmanager
import unittest

import clock212
from independent212 import recount


@contextmanager
def substitute(container, key, value):
    original = container[key]
    container[key] = value
    try:
        yield
    finally:
        container[key] = original


class RecountTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.registration = clock212.example_registration()
        cls.raw = clock212.model(cls.registration)
        cls.events = {row["label"]: row for row in cls.raw["events"]}

    def reject(self, container, key, substitution, diagnostic):
        with substitute(container, key, substitution):
            with self.assertRaisesRegex(ValueError, diagnostic):
                recount(self.raw, self.registration)

    def test_six_cells_and_twenty_four_reserved_phases(self):
        actual = recount(self.raw, self.registration)
        self.assertEqual(actual["capacity"], dict(per_direction=[24] * 6, limit=32))
        self.assertEqual(len(self.raw["events"]), 43)
        self.assertEqual(
            {key: cell["samples"] for key, cell in actual["cells"].items()},
            {"128-inflight_1": 15000, "128-util_50": 18000, "128-util_80": 28800,
             "4096-inflight_1": 15000, "4096-util_50": 15000, "4096-util_80": 24000},
        )
        for key, cell in actual["cells"].items():
            with self.subTest(key=key):
                self.assertEqual(cell["end_ns"] - cell["start_ns"], 30_000_000_000)
                self.assertEqual(cell["r9_idle_ns"], 1_200_000)
                self.assertEqual(cell["r9_loaded_ns"], 1_200_000)
                self.assertEqual(cell["p99_ns"], 100000 if key.endswith("inflight_1") else 100001)

    def test_get_duplicate_id(self):
        row = self.events["read-128-util_50/get"]["body"]["attempts"][1]
        self.reject(row, 0, 0, "GET/load ID")

    def test_get_missed_absolute_release(self):
        row = self.events["read-128-util_50/get"]["body"]["attempts"][1]
        self.reject(row, 1, row[1] + 1, "GET/load ID")

    def test_get_rank_uses_raw_full_latency(self):
        rows = self.events["read-128-util_50/get"]["body"]["attempts"]
        indices = range(1200, 1381)
        original = [rows[i][3] for i in indices]
        try:
            for i in indices:
                rows[i][3] += 500
            result = recount(self.raw, self.registration)
            self.assertEqual(result["cells"]["128-util_50"]["p99_ns"], 100501)
        finally:
            for i, value in zip(indices, original):
                rows[i][3] = value

    def test_r9_rank_uses_raw_rtt(self):
        rows = self.events["idle/measurement"]["body"]["probes"]
        indices = range(101)
        original = [rows[i][5] for i in indices]
        try:
            for i in indices:
                rows[i][5] += 100
            result = recount(self.raw, self.registration)
            self.assertEqual(result["cells"]["128-util_50"]["r9_idle_ns"], 1_200_100)
        finally:
            for i, value in zip(indices, original):
                rows[i][5] = value

    def test_r9_foreign_response(self):
        rows = self.events["idle/measurement"]["body"]["probes"]
        self.reject(rows[0], 7, rows[1][7], "R9 packet identity")

    def test_r9_same_direction_overlap(self):
        rows = self.events["idle/measurement"]["body"]["probes"]
        self.reject(rows[0], 5, rows[6][3] + 1, "R9 absolute release or direction overlap")

    def test_r9_endpoint_substitution(self):
        body = self.events["idle/preflight"]["body"]
        self.reject(body, "endpoint", "/cluster/diagnostics/rtt/other",
                    "R9 authenticated peers or endpoint")

    def test_r9_peer_substitution(self):
        body = self.events["idle/warmup"]["body"]
        self.reject(body, "peers", body["peers"][::-1], "R9 authenticated peers or endpoint")

    def test_r9_control_phase_duration(self):
        event = self.events["idle/warmup"]
        self.reject(event, "end_ns", event["end_ns"] + 1, "event chronology")

    def test_r9_missing_exchange(self):
        body = self.events["idle/measurement"]["body"]
        self.reject(body, "probes", body["probes"][:-1], "R9 row count")

    def test_event_gap(self):
        event = self.events["idle/preflight"]
        self.reject(event, "start_ns", event["start_ns"] + 1, "event chronology")

    def test_event_overlap(self):
        event = self.events["idle/preflight"]
        self.reject(event, "start_ns", event["start_ns"] - 1, "event chronology")

    def test_window_duration(self):
        event = self.events["idle/measurement"]
        self.reject(event, "end_ns", event["end_ns"] - 1, "event chronology")

    def test_r11_triple_member_substitution(self):
        member = self.events["read-4096-util_80/measurement"]["after"]["roster"][2]
        self.reject(member, "birth", member["birth"] + 1, "R11 substitution")

    def test_r11_before_and_after_substitution(self):
        for side in ("before", "after"):
            with self.subTest(side=side):
                member = self.events["idle/preflight"][side]["roster"][1]
                self.reject(member, "generation", member["generation"] + 1, "R11 substitution")

    def test_foreign_registration(self):
        event = self.events["idle/measurement"]
        self.reject(event, "binding_sha256", "0" * 64, "event order or registration")

    def test_r9_missing_group(self):
        self.reject(self.raw, "events", self.raw["events"][:-3], "event order or registration")

    def test_r9_extra_group(self):
        self.reject(self.raw, "events", self.raw["events"] + [self.raw["events"][-3]],
                    "wrong R9 group count or extra event")

    def test_killed_get_cannot_certify_complete(self):
        drain = self.events["read-128-inflight_1/get"]["body"]["drain"]
        self.reject(drain, "result", -9, "GET/load drain")

    def test_stopped_prefix_cannot_certify_complete(self):
        prefix = clock212.model(self.registration, {"idle/measurement": "direction_busy"})
        self.assertEqual(prefix["status"], "stopped")
        with self.assertRaisesRegex(ValueError, "complete virtual cycle required"):
            recount(prefix, self.registration)
        prefix["status"], prefix["reason"] = "complete", None
        with self.assertRaisesRegex(ValueError, "R9 phase identity"):
            recount(prefix, self.registration)


if __name__ == "__main__":
    unittest.main()
