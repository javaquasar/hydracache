import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / directory) for directory in ("local188", "local189")]

import rv7_observer as rv7


PHASES = ("saturation-1", "saturation-2", "inflight_1", "util_50", "util_80")
OPEN = {"accepted_total": 1, "active_connections": 1, "closed_total": 0,
        "rejected_total": 0, "pending_invocations": 0}
CLOSED = dict(OPEN, active_connections=0, closed_total=1)


class ObserverTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.ports = [14500, 14501, 14502]
        self.primary = [0] * 71 + [1] * 90 + [2] * 110
        self.grid = {
            "members": [{"slot": slot, "admin_addr": f"127.0.0.1:{port}"}
                        for slot, port in enumerate(self.ports)],
            "owners": [{"primary": owner} for owner in self.primary],
        }
        self.counts = [0, 0, 0]
        self.direct_override = {}
        self.metrics_override = {}
        self.client_override = {}
        self.hc2_override = {}
        self.closed = set()
        self.http = self.enterContext(patch.object(rv7, "_http_get", side_effect=self.get))
        self.observer = rv7.Observer(self.root, self.grid)

    def get(self, port, path, headers):
        slot = self.ports.index(port)
        if path == "/metrics":
            self.assertEqual(headers, {})
            fields = {"direct_total": self.direct_override.get(slot, self.counts[slot]),
                      "proxy_total": 0, "stale_owner_total": 0, "backpressure_total": 0}
            fields.update(self.metrics_override.get(slot, {}))
            return ("# omitted unrelated metric and label\n"
                    'hydracache_unrelated_total{key="test-secret"} 3\n'
                    + "".join(f"hydracache_imap_{key} {value}\n" for key, value in fields.items()))
        self.assertEqual(path, "/management/v1/clients")
        self.assertEqual(headers, {"x-hydracache-client-id": "rv7-observer",
                                   "x-hydracache-tenant": "system",
                                   "x-hydracache-management-read": "true"})
        counters = CLOSED if slot in self.closed else OPEN
        hc2 = dict(counters, protocol="hc2", version="hc-2-alpha", address="127.0.0.1:14500")
        hc2.update(self.hc2_override.get(slot, {}))
        data = dict(counters, schema_version=1, protocols=[hc2], detail_available=False)
        data.update(self.client_override.get(slot, {}))
        return json.dumps({"schema_version": 1, "completeness": "partial", "data": data})

    def event(self, kind, **fields):
        sdk = [{"submitted": count, "completed": count, "failed": 0, "cancelled": 0,
                "late": 0, "pending": 0} for count in self.counts]
        return dict(event=kind, sdk=sdk, **fields)

    def start(self):
        self.observer.barrier(self.event("identity"))
        self.observer.barrier(self.event("status", label="native-before", slot=2))

    def make_plan(self, phase):
        rows = []
        for ident in range(10000):
            partition = ident % 271
            owner = self.primary[partition]
            rows.append(dict(id=ident, owner=owner, endpoint=owner, partitions=[partition], operation="get"))
        return dict(phase=phase, family="read", route="owner", payload_bytes=128,
                    placement={"primary": self.primary}, slots=rows)

    def write_plan(self, plan):
        path = self.root / "i5-native" / f"128-{plan['phase']}" / "plan.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(plan), encoding="utf-8")

    def preload(self, phase, plan=None):
        self.write_plan(self.make_plan(phase) if plan is None else plan)
        for owner in self.primary:
            self.counts[owner] += 1
        return self.event("preload_end", phase=phase, confirmed=271)

    def drained(self, phase):
        for ident in range(10000):
            self.counts[self.primary[ident % 271]] += 1
        return self.event("drained", phase=phase, active=0)

    def complete(self):
        self.start()
        for phase in PHASES:
            self.observer.barrier(self.preload(phase))
            self.observer.barrier(self.drained(phase))
        self.observer.barrier(self.event("complete"))

    def test_full_witness_waits_for_each_closed_connection(self):
        self.complete()
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.observer.foreign_issues
        self.closed.update({0, 2})
        with patch.object(rv7.time, "sleep", side_effect=lambda _: self.closed.add(1)) as sleep:
            self.observer.barrier({"event": "disconnected"})
        sleep.assert_called_once()
        self.assertEqual(self.observer.foreign_issues, 0)
        first_preload = self.observer.records[2]
        member_rows = first_preload["samples"][0]["slots"]
        self.assertEqual([row["imap"]["direct_total"] for row in member_rows], [71, 90, 110])
        self.assertEqual(sum(self.counts), len(PHASES) * 10271)
        final = self.observer.records[-1]
        self.assertEqual(len(final["samples"]), 2)
        self.assertNotIn("sdk", final)
        self.assertEqual(self.http.call_count, (len(self.observer.records) + 1) * 6)
        evidence = json.dumps(self.observer.records)
        for secret in ("test-secret", "127.0.0.1", "rv7-observer", "x-hydracache"):
            self.assertNotIn(secret, evidence)

    def test_foreign_direct_on_idle_fails_even_with_clean_sdk(self):
        self.observer.barrier(self.event("identity"))
        self.direct_override[1] = 1
        with self.assertRaisesRegex(ValueError, "slot 1 IMap: direct_total"):
            self.observer.barrier(self.event("status", label="native-before", slot=2))
        self.assertEqual(self.observer.records[-1]["samples"][0]["slots"][1]["imap"]["direct_total"], 1)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.observer.foreign_issues
        self.direct_override.clear()
        with self.assertRaisesRegex(ValueError, "continuation"):
            self.observer.barrier(self.event("status", label="native-before", slot=2))

    def test_preload_checks_each_slot_even_if_sum_is_correct(self):
        self.start()
        event = self.preload(PHASES[0])
        self.direct_override.update({0: self.counts[0] + 1, 2: self.counts[2] - 1})
        with self.assertRaisesRegex(ValueError, "slot 0 IMap: direct_total"):
            self.observer.barrier(event)

    def test_gets_check_each_slot_even_if_sum_is_correct(self):
        self.start()
        self.observer.barrier(self.preload(PHASES[0]))
        event = self.drained(PHASES[0])
        self.direct_override.update({0: self.counts[0] - 1, 1: self.counts[1] + 1})
        with self.assertRaisesRegex(ValueError, "slot 0 IMap: direct_total"):
            self.observer.barrier(event)

    def test_sdk_mismatch_and_cancelled_invocations_fail(self):
        for field in ("submitted", "completed", "failed", "cancelled", "late", "pending"):
            with self.subTest(field=field):
                self.counts[:] = [0, 0, 0]
                self.observer = rv7.Observer(self.root, self.grid)
                self.start()
                self.observer.barrier(self.preload(PHASES[0]))
                event = self.drained(PHASES[0])
                event["sdk"][2][field] += 1
                with self.assertRaisesRegex(ValueError, f"slot 2 SDK: {field}"):
                    self.observer.barrier(event)

    def test_nonzero_forbidden_route_counter_rejects_identity(self):
        for field in ("proxy_total", "stale_owner_total", "backpressure_total"):
            with self.subTest(field=field):
                self.observer = rv7.Observer(self.root, self.grid)
                self.metrics_override[2] = {field: 1}
                with self.assertRaisesRegex(ValueError, f"slot 2 IMap: {field}"):
                    self.observer.barrier(self.event("identity"))

    def test_malformed_or_missing_metric_rejects_identity(self):
        for value in ("-1", "0.0", "NaN", "18446744073709551616", "0\nhydracache_imap_direct_total 0"):
            with self.subTest(value=value):
                self.observer = rv7.Observer(self.root, self.grid)
                self.direct_override[0] = value
                with self.assertRaisesRegex(ValueError, "IMap direct_total"):
                    self.observer.barrier(self.event("identity"))
        for body in ("", 'hydracache_imap_direct_total{extra="x"} 0\n'):
            with self.assertRaisesRegex(ValueError, "IMap"):
                rv7._imap_counters(body)

    def test_clients_disallow_extra_connections_rejects_and_pending_invocations(self):
        for counters, mismatch in ((dict(accepted_total=2, closed_total=1), "accepted_total"),
                                   (dict(active_connections=0), "active_connections"),
                                   (dict(rejected_total=1), "rejected_total"),
                                   (dict(pending_invocations=1), "pending_invocations")):
            with self.subTest(counters=counters):
                self.observer = rv7.Observer(self.root, self.grid)
                self.hc2_override[0] = counters
                with self.assertRaisesRegex(ValueError, f"slot 0 HC/2: {mismatch}"):
                    self.observer.barrier(self.event("identity"))

    def test_missing_hc2_and_unknown_lifecycle_protocol_reject(self):
        for rows, reason in (([], "missing HC/2"), ([{"protocol": "hc1"}], "unaccounted"),
                             ([{"protocol": "hc2", **OPEN}] * 2, "unaccounted")):
            with self.subTest(rows=rows):
                self.observer = rv7.Observer(self.root, self.grid)
                self.client_override[0] = {"protocols": rows}
                with self.assertRaisesRegex(ValueError, reason):
                    self.observer.barrier(self.event("identity"))

    def test_no_disconnect_witness_when_one_channel_stays_open(self):
        self.complete()
        self.closed.update({0, 2})
        with patch.object(rv7, "CLOSE_TIMEOUT", 0), self.assertRaisesRegex(ValueError, "disconnect"):
            self.observer.barrier({"event": "disconnected"})
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.observer.foreign_issues

    def test_invalid_plan_and_early_completion_fail(self):
        self.start()
        plan = self.make_plan(PHASES[0])
        plan["slots"][271]["endpoint"] = 1
        with self.assertRaisesRegex(ValueError, "I5 plan row: endpoint"):
            self.observer.barrier(self.preload(PHASES[0], plan))
        self.counts[:] = [0, 0, 0]
        self.observer = rv7.Observer(self.root, self.grid)
        self.start()
        with self.assertRaisesRegex(ValueError, "unexpected observation barrier"):
            self.observer.barrier(self.event("complete"))


class HttpTests(unittest.TestCase):
    def test_http_status_is_checked_without_following_redirect_or_exposing_body(self):
        with patch.object(rv7, "HTTPConnection") as connect:
            conn = connect.return_value
            conn.getresponse.return_value.status = 302
            with self.assertRaisesRegex(ValueError, "/management/v1/clients returned HTTP 302"):
                rv7._http_get(14500, rv7.CLIENT_PATH, rv7.READ_HEADERS)
        connect.assert_called_once_with("127.0.0.1", 14500, timeout=1)
        conn.request.assert_called_once_with("GET", rv7.CLIENT_PATH, headers=rv7.READ_HEADERS)
        conn.getresponse.return_value.read.assert_not_called()
        conn.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
