import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / directory) for directory in ("local188", "local189")]

import rv7_observer as rv7


P3_NAMES = ("enabled", "admitted_pairs_total", "started_followers_before_head_ready_total",
            "completed_pairs_total", "incompatible_followers_total", "serial_limit_total", "serial_busy_total")
REASONS = ("correlation", "window_full", "head_reply", "operation", "ineligible_get",
           "same_partition", "different_authority")
PORTS = (14500, 14501, 14502)
OWNERS = [0] * 71 + [1] * 90 + [2] * 110
LOADS = ("inflight_1", "util_50", "util_80")


def metrics(values, reasons):
    head = "hydracache_hc2_od7_p3_"
    return ("".join(f"{head}{field} {value}\n" for field, value in values.items())
            + "".join(f'{head}incompatible_followers_by_reason_total{{reason="{reason}"}} {value}\n'
                      for reason, value in reasons.items()))


class ComparisonObserverTests(unittest.TestCase):
    def setUp(self):
        self.http = self.enterContext(patch.object(rv7, "_http_get", side_effect=self.get))
        self.enterContext(patch.object(rv7, "read", side_effect=self.plan))
        self.reset("p3")

    def reset(self, mode):
        self.counts = [0, 0, 0]
        self.values = [dict.fromkeys(P3_NAMES, 0) for _ in PORTS]
        self.reasons = [dict.fromkeys(REASONS, 0) for _ in PORTS]
        for value in self.values:
            value["enabled"] = int(mode == "p3")
        self.metrics_override = {}
        self.closed = set()
        self.grid = {"members": [{"slot": slot, "admin_addr": f"127.0.0.1:{port}"}
                                 for slot, port in enumerate(PORTS)],
                     "owners": [{"primary": owner} for owner in OWNERS]}
        self.observer = rv7.Observer(Path("mock-run"), self.grid, mode=mode)

    def get(self, port, path, headers):
        slot = PORTS.index(port)
        if path == "/metrics":
            self.assertEqual(headers, {})
            imap = dict(direct_total=self.counts[slot], proxy_total=0, stale_owner_total=0, backpressure_total=0)
            p3 = self.metrics_override.get(slot, metrics(self.values[slot], self.reasons[slot]))
            return "".join(f"hydracache_imap_{key} {value}\n" for key, value in imap.items()) + p3
        self.assertEqual(path, "/management/v1/clients")
        counters = dict(accepted_total=1, active_connections=int(slot not in self.closed),
                        closed_total=int(slot in self.closed), rejected_total=0, pending_invocations=0)
        return json.dumps(dict(schema_version=1, data=dict(counters, schema_version=1,
                                                           protocols=[dict(counters, protocol="hc2")])))

    def plan(self, path):
        phase = path.parent.name.removeprefix("128-")
        slots = []
        for ident in range(10_000):
            part = ident % 271
            owner = OWNERS[part]
            slots.append(dict(id=ident, partitions=[part], owner=owner, endpoint=owner, operation="get"))
        return dict(route="owner", family="read", phase=phase, payload_bytes=128,
                    placement={"primary": OWNERS}, slots=slots)

    def event(self, kind, **fields):
        return dict(event=kind, sdk=[dict(submitted=count, completed=count, failed=0, cancelled=0, late=0, pending=0)
                                     for count in self.counts], **fields)

    def start(self):
        self.observer.barrier(self.event("identity"))
        self.observer.barrier(self.event("status", label="native-before", slot=2))

    def preload(self, phase):
        for owner in OWNERS:
            self.counts[owner] += 1
        return self.event("preload_end", phase=phase, confirmed=271)

    def drained(self, phase):
        for ident in range(10_000):
            self.counts[OWNERS[ident % 271]] += 1
        return self.event("drained", phase=phase, active=0)

    def add_pairs(self, slot, admitted, started=None, completed=None):
        row = self.values[slot]
        row["admitted_pairs_total"] += admitted
        row["started_followers_before_head_ready_total"] += admitted if started is None else started
        row["completed_pairs_total"] += admitted if completed is None else completed

    def paced_start(self):
        self.start()
        self.observer.barrier(self.preload("inflight_1"))
        self.observer.barrier(self.drained("inflight_1"))
        self.observer.barrier(self.preload("util_50"))

    def test_comparison_records_all_metrics_from_the_imap_scrape(self):
        for mode in ("sequential", "p3"):
            with self.subTest(mode=mode):
                self.reset(mode)
                self.http.reset_mock()
                self.start()
                for phase in LOADS:
                    self.observer.barrier(self.preload(phase))
                    if mode == "p3" and phase != LOADS[0]:
                        self.add_pairs(0, 2, started=1)
                        self.values[1]["incompatible_followers_total"] += 1
                        self.reasons[1]["same_partition"] += 1
                    self.observer.barrier(self.drained(phase))
                self.observer.barrier(self.event("complete"))
                self.closed.update(range(3))
                self.observer.barrier(dict(event="disconnected"))
                self.assertEqual(self.observer.foreign_issues, 0)
                records = self.observer.records
                self.assertEqual(len(records), 10)
                self.assertEqual(self.http.call_count, len(records) * 6)
                snapshot = records[-1]["samples"][-1]["slots"]
                for slot, row in enumerate(snapshot):
                    self.assertEqual(row["imap"]["direct_total"], self.counts[slot])
                    self.assertEqual(row["p3"], dict(self.values[slot],
                                                     incompatible_followers_by_reason_total=self.reasons[slot]))

    def test_comparison_rejects_ladder_and_cannot_finish_after_one_cell(self):
        self.start()
        with self.assertRaisesRegex(ValueError, "phase order"):
            self.observer.barrier(self.preload("saturation-1"))
        self.reset("p3")
        self.start()
        self.observer.barrier(self.preload("inflight_1"))
        self.observer.barrier(self.drained("inflight_1"))
        with self.assertRaisesRegex(ValueError, "unexpected observation barrier"):
            self.observer.barrier(self.event("complete"))
        with self.assertRaisesRegex(ValueError, "invalid V3 comparison mode"):
            rv7.Observer(Path("mock-run"), self.grid, mode="serial")

    def test_all_slots_require_complete_well_formed_metric_sets(self):
        base = metrics(self.values[2], self.reasons[2])
        substitutions = (
            ("", "missing P3 metrics"),
            (base.replace("_enabled 1\n", "_enabled 0\n"), "slot 2 P3: wrong enabled gauge"),
            (base.replace("_serial_limit_total 0", "_serial_limit_total -1"), "invalid P3 metric"),
            (base.replace("_serial_limit_total 0", "_serial_limit_total 18446744073709551616"),
             "invalid P3 serial_limit_total"),
            (base.replace('reason="correlation"', 'reason="unrecognized"'), "invalid or duplicate P3 reason"),
            ("".join(base.splitlines(keepends=True)[:-1]), "missing P3 reasons"),
            (base + base.splitlines(keepends=True)[0], "duplicate P3 counter"),
            (base + base.splitlines(keepends=True)[-1], "duplicate P3 reason"),
            (base + "hydracache_hc2_od7_p3_unknown_total 0\n", "unknown, labelled or duplicate P3 counter"),
        )
        for body, error in substitutions:
            with self.subTest(error=error, body=body[-100:]):
                self.reset("p3")
                self.metrics_override[2] = body
                with self.assertRaisesRegex(ValueError, error):
                    self.observer.barrier(self.event("identity"))

    def test_zero_pair_budget_outside_p3_paced_drains(self):
        for mode, phase in (("p3", "inflight_1"), ("sequential", "util_50")):
            with self.subTest(mode=mode, phase=phase):
                self.reset(mode)
                if phase == "util_50":
                    self.paced_start()
                else:
                    self.start()
                    self.observer.barrier(self.preload(phase))
                self.add_pairs(1, 1)
                with self.assertRaisesRegex(ValueError, "slot 1 P3: pairs exceed"):
                    self.observer.barrier(self.drained(phase))

        self.reset("p3")
        self.start()
        self.observer.barrier(self.preload("inflight_1"))
        self.observer.barrier(self.drained("inflight_1"))
        self.add_pairs(2, 1)
        with self.assertRaisesRegex(ValueError, "slot 2 P3: pairs exceed"):
            self.observer.barrier(self.preload("util_50"))

    def test_paced_pair_balance_and_budget_use_each_slots_get_delta(self):
        for admitted, started, completed, error in (
            (1, 2, 1, "unbalanced"),
            (1, 1, 0, "unbalanced"),
            (1, 0, 2, "unbalanced"),
            (1500, 1, 1500, "pairs exceed"),
        ):
            with self.subTest(admitted=admitted, started=started, completed=completed):
                self.reset("p3")
                self.paced_start()
                self.add_pairs(0, admitted, started, completed)
                with self.assertRaisesRegex(ValueError, f"slot 0 P3: {error}"):
                    self.observer.barrier(self.drained("util_50"))

    def test_reasons_balance_and_each_reason_is_monotone(self):
        self.paced_start()
        self.reason_totals(1, correlation=1)
        self.observer.barrier(self.drained("util_50"))
        self.reason_totals(1, correlation=0, window_full=1)
        with self.assertRaisesRegex(ValueError, r"slot 1 P3: counter decreased \(correlation\)"):
            self.observer.barrier(self.preload("util_80"))

        self.reset("p3")
        self.start()
        self.reason_totals(2, correlation=1)
        with self.assertRaisesRegex(ValueError, "slot 1 P3: reason totals disagree"):
            self.observer.barrier(self.preload("inflight_1"))

    def test_serial_fallback_invalidates_a_paced_position(self):
        for key in ("serial_limit_total", "serial_busy_total"):
            self.reset("p3")
            self.paced_start()
            self.values[1][key] = 1
            with self.assertRaisesRegex(ValueError, "unexpected serial fallback"):
                self.observer.barrier(self.drained("util_50"))

    def test_spurious_serial_or_preload_activity(self):
        for mode in ("sequential", "p3"):
            for key in ("serial_limit_total", "serial_busy_total", "incompatible_followers_total"):
                self.reset(mode)
                self.start()
                self.values[1][key] = 1
                if key == "incompatible_followers_total":
                    self.reasons[1]["operation"] = 1
                with self.assertRaisesRegex(ValueError, "outside a paced"):
                    self.observer.barrier(self.preload("inflight_1"))

    def reason_totals(self, total, **reasons):
        self.values[1]["incompatible_followers_total"] = total
        self.reasons[1].update(reasons)

    def test_pair_counter_cannot_reset_at_next_barrier(self):
        self.paced_start()
        self.add_pairs(2, 2)
        self.observer.barrier(self.drained("util_50"))
        self.add_pairs(2, -2)
        with self.assertRaisesRegex(ValueError, r"slot 2 P3: counter decreased \(admitted_pairs_total\)"):
            self.observer.barrier(self.preload("util_80"))

    def test_followers_cannot_catch_up_from_a_previous_phase(self):
        self.paced_start()
        self.add_pairs(2, 2, started=1)
        self.observer.barrier(self.drained("util_50"))
        self.observer.barrier(self.preload("util_80"))
        self.add_pairs(2, 0, started=1)
        with self.assertRaisesRegex(ValueError, "slot 2 P3: unbalanced"):
            self.observer.barrier(self.drained("util_80"))

    def test_disconnect_rechecks_p3_during_poll(self):
        self.start()
        for phase in LOADS:
            self.observer.barrier(self.preload(phase))
            self.observer.barrier(self.drained(phase))
        self.observer.barrier(self.event("complete"))
        self.closed.update({0, 1})

        def finish(_):
            self.closed.add(2)
            self.values[2]["enabled"] = 0

        with patch.object(rv7.time, "sleep", side_effect=finish) as sleep:
            with self.assertRaisesRegex(ValueError, "slot 2 P3: wrong enabled gauge"):
                self.observer.barrier(dict(event="disconnected"))
        sleep.assert_called_once()
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.observer.foreign_issues


if __name__ == "__main__":
    unittest.main()
