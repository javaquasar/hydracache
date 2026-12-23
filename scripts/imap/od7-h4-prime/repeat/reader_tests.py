"""Positive and negative controls for §161 source masks and observer gates."""

from collections import Counter
from copy import deepcopy
from types import SimpleNamespace
import unittest

import reader
import reader_observer


MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"


def registered(sensors="both", stage="calibration", generator="linux", policy="E"):
    short = stage == "calibration"
    return dict(schema_version=2, kind="owner_get", map_sha256=MAP, sensors=sensors, stage=stage,
                order="ABBA" if short else "ABBABAAB", warmup_operations=271 if short else 1024,
                operations_per_block=1024 if short else (16_384 if generator == "c1" else 12_288),
                arm_a={"marked": False, "generator": generator},
                arm_b={"marked": sensors != "off", "generator": generator}, quickack_variant=policy)


def server_sample():
    phase = dict(passed=True, transport=None,
                 phase={"planned": 2, "attempts": [{"id": 0, "endpoint_slot": 0}, {"id": 1, "endpoint_slot": 1}]},
                 request_identities={"rows": [{"id": 0, "generation": 75_001, "correlation": 9},
                                              {"id": 1, "generation": 75_002, "correlation": 9}],
                                     "repeated_stages": 0})
    capture = dict(scope="process_relative_monotonic_ns", epoch=2, errors=[], rows=[], receipts=[])
    for slot in (0, 1):
        stable = [str(75_001 + slot), "9"]
        context = f"{slot+1:032x}"
        events = [
            ("hc2_dispatch", stable),
            ("index_done", ["10"]),
            ("h2_get_read_index_context", [*stable, context]),
            ("hc2_read_quorum", [*stable, "10"]),
            ("owner_read", ["true", "15", "1", "10", "0", "0", "0"]),
            ("hc2_dispatch_done", stable),
            ("hc2_reply_grpc_poll", stable),
        ]
        for stamp, (event, fields) in enumerate(events, 101):
            capture["rows"].append({"slot": slot, "server_mono_ns": stamp, "event": event,
                                    "fields": fields, "context": context if event in {"index_done", "owner_read"} else "0"*32})
        capture["receipts"].append(dict(written=len(events), dropped=0, total_file_bytes=280))
    capture["receipts"].append(dict(written=0, dropped=0, total_file_bytes=0))
    return phase, capture


class RepeatReaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pair, cls.prime = reader.private_readers()

    def test_registration_and_window_matrix(self):
        for sensors, flags in {"sdk": (True, False), "server": (False, True), "both": (True, True)}.items():
            for stage in ("calibration", "observation"):
                spec = registered(sensors=sensors, stage=stage)
                reader.validate_spec(spec, stage)
                self.assertEqual(reader.sensor_flags(spec, spec["arm_b"], "measurement"), flags)
                for arm, phase in (("arm_a", "measurement"), ("arm_a", "warmup"), ("arm_b", "warmup")):
                    self.assertEqual(reader.sensor_flags(spec, spec[arm], phase), (False, False))
        for stage in ("aa", "policy_comparison"):
            reader.validate_spec(registered("off", stage, "c1"), stage)

    def test_wrong_denominators_masks_or_population(self):
        spec = registered(stage="observation", generator="c1")
        reader.validate_spec(spec, "observation")
        for mutation in (
                lambda row: row.update(operations_per_block=12_288),
                lambda row: row.update(map_sha256="0"*64),
                lambda row: row.update(sensors="server"),
                lambda row: row.update(sensors="off"),
                lambda row: row.update(arm_b={"generator": "linux", "marked": True})):
            variant = deepcopy(spec)
            mutation(variant)
            with self.assertRaises(ValueError):
                reader.validate_spec(variant, "observation")
        spec = registered(sensors="sdk")
        spec["profile"] = "instrumented"
        with self.assertRaisesRegex(ValueError, "sensor profile"):
            reader.validate_spec(spec, "calibration")

    def test_server_only_joins_without_sdk_timestamps(self):
        phase, capture = server_sample()
        before = deepcopy(phase)
        reader.verify_sensor_phase(phase, False, True, set(), "observe")
        result = reader.verify_server(self.pair, capture, phase, False, True, set(), "observe")
        self.assertEqual(result["joined"], 2)
        self.assertEqual(result["joined_by_slot"], [1, 1, 0])
        self.assertEqual(before, phase)
        self.assertIsNone(phase["transport"])

    def test_server_identity_missing_generation_and_id_substitution(self):
        for mutation in (
                lambda column: column["rows"].pop(),
                lambda column: column["rows"][0].update(generation=75_002),
                lambda column: column["rows"][0].update(id=1),
                lambda column: column["rows"][0].update(invoke_submit_ns=100),
                lambda column: column.update(repeated_stages=1)):
            phase, _ = server_sample()
            mutation(phase["request_identities"])
            with self.assertRaises(ValueError):
                reader.verify_sensor_phase(phase, False, True, set(), "observe")

    def test_swap_blocks_or_reuse_generation_correlation_fails(self):
        first, capture = server_sample()
        second = deepcopy(first)
        for row in second["request_identities"]["rows"]:
            row["correlation"] += 1
        with self.assertRaisesRegex(ValueError, "foreign server invocation"):
            reader.verify_server(self.pair, capture, second, False, True, set(), "other block")
        seen = set()
        reader.verify_sensor_phase(first, False, True, seen, "observe")
        with self.assertRaisesRegex(ValueError, "reused request identity"):
            reader.verify_sensor_phase(first, False, True, seen, "other block")

    def test_lost_or_extra_server_stages_rejected(self):
        phase, capture = server_sample()
        for event in reader.SERVER_EVENTS | {"index_done", "owner_read"}:
            altered = deepcopy(capture)
            removed = next(i for i, row in enumerate(altered["rows"]) if row["event"] == event)
            slot = altered["rows"].pop(removed)["slot"]
            altered["receipts"][slot]["written"] -= 1
            with self.assertRaisesRegex(ValueError, "incomplete server ReadIndex join|foreign server invocation"):
                reader.verify_server(self.pair, altered, phase, False, True, set(), event)
        altered = deepcopy(capture)
        row = deepcopy(altered["rows"][0])
        row["fields"][1] = "91"
        altered["rows"].append(row)
        altered["receipts"][0]["written"] += 1
        with self.assertRaisesRegex(ValueError, "foreign server invocation"):
            reader.verify_server(self.pair, altered, phase, False, True, set(), "extra")

    def test_server_receipt_must_count_every_parsed_record(self):
        phase, capture = server_sample()
        capture["receipts"][0]["written"] -= 1
        with self.assertRaisesRegex(ValueError, "count differs"):
            reader.verify_server(self.pair, capture, phase, False, True, set(), "observe")

    def test_off_phases_reject_hidden_sensors(self):
        phase, server = server_sample()
        with self.assertRaisesRegex(ValueError, "identities in the wrong window"):
            reader.verify_sensor_phase(phase, False, False, set(), "warmup")
        del phase["request_identities"]
        phase["transport"] = {"rows": []}
        with self.assertRaisesRegex(ValueError, "SDK timestamp evidence"):
            reader.verify_sensor_phase(phase, False, False, set(), "arm A")
        with self.assertRaisesRegex(ValueError, "server marks on an unmarked block"):
            reader.verify_server(self.pair, server, phase, True, False, set(), "SDK-only")

    def test_lost_or_foreign_sdk_stage_rejected_before_success(self):
        phase, _ = server_sample()
        del phase["request_identities"]
        phase["phase"]["attempts"] = [dict(endpoint_slot=0, primary={"start_ns": 10, "reply_ns": 50},
                                         done_ns=60, scheduled_ns=0)]
        phase["phase"]["planned"] = 1
        event = dict(id=0, generation=75_001, correlation=9, invoke_submit_ns=20,
                     grpc_request_stream_poll_ns=30, grpc_decoded_response_ns=40, invoke_done_ns=45)
        phase["transport"] = {"rows": [event], "tcp_wire": None, "repeated_stages": 0}
        self.assertTrue(self.pair.verify_transport(phase, True, True, set(), "SDK")["complete"])
        for field, value in (("grpc_request_stream_poll_ns", None), ("generation", 75_002), ("id", 1)):
            changed = deepcopy(phase)
            changed["transport"]["rows"][0][field] = value
            with self.assertRaises(ValueError):
                self.pair.verify_transport(changed, True, True, set(), "SDK")

    def test_cpu_uses_same_integer_upper_bound_as_full_marker_gate(self):
        cells = {"all": {"clock": dict(a_p99_ns=100, b_p99_ns=105, within_5_percent=True)}}
        self.assertTrue(reader.marker_contrast({"A": 352, "B": 352}, 32, cells)["passed"])
        self.assertFalse(reader.marker_contrast({"A": 352, "B": 353}, 32, cells)["passed"])
        cells["all"]["clock"]["within_5_percent"] = False
        self.assertFalse(reader.marker_contrast({"A": 352, "B": 352}, 32, cells)["passed"])


class RepeatObserverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.observer = reader_observer.private_observer()

    def test_c1_inputs_and_paced_tail_are_separate(self):
        spec = registered(stage="observation", generator="c1", policy="B")
        spec.update(reference_sha256="a"*64, profile="instrumented")
        run = dict(spec, network_kind="private_netns", observation_sensors="both")
        args = SimpleNamespace(variant="B", map_sha256=MAP, reference_sha256="a"*64)
        self.assertEqual(self.observer.validate_run(run, spec, args), ("observation", "c1", spec["order"]))
        with self.assertRaisesRegex(ValueError, "full observation"):
            self.observer.validate_run(dict(run, operations_per_block=12_288),
                                       dict(spec, operations_per_block=12_288), args)
        self.assertFalse(self.observer.tail_required("observation", "c1", "B"))
        self.assertTrue(self.observer.tail_required("observation", "linux", "B"))

    def test_c1_b_requires_resolved_order_and_pause_in_each_run(self):
        tally = Counter()
        event = dict(status="resolved", window_link_candidate=True,
                     outstanding_class="standalone_window_update", window_pause="at_least_25ms",
                     window_ack_vs_reply_tx="before_tx", block=1, id=99, slot=2,
                     final_write_to_tx_prefix_ns=[25_000_000, 25_001_000])
        matched, stops = self.observer.arm_gates("observation", "c1", "B", [event], tally, {})
        self.assertEqual(stops, [])
        self.assertEqual(matched["c1_b_positive_control"]["resolved_pauses"][0]["id"], 99)
        for field, value in (("window_ack_vs_reply_tx", "after_tx"), ("status", "unresolved"),
                             ("outstanding_class", "previous_reply_data"),
                             ("window_pause", "indeterminate"), ("window_link_candidate", False)):
            changed = dict(event, **{field: value})
            _, stops = self.observer.arm_gates("observation", "c1", "B", [changed], tally, {})
            self.assertIn(reader_observer.C1_POSITIVE_STOP, stops)


if __name__ == "__main__":
    unittest.main()
