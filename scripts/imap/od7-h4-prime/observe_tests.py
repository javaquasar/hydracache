"""Offline observer regressions on synthetic metadata and retained §156/§159 data."""

import gzip
import json
import tempfile
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from observe_install import OBSERVER, Overlay, ROOT, runtime, workspace
from observe_replay import (
    PAUSE_NS, ack_relative, arm_gates, counter_receipt, delivery, frame_index, h5,
    native_identity, pause_attribution, rank, read_shape, replay, strict_full, validate_run,
    verify_read_coverage, window_witness,
)


class OverlayTests(unittest.TestCase):
    def test_current_anchors_preserve_standard_and_mutate_no_inputs(self):
        overlay = Overlay(ROOT)
        workspace(overlay)
        path = "crates/hydracache-client-hc2/src/grpc.rs"
        original = (ROOT / path).read_text(encoding="utf-8")
        observed = overlay.files[path]
        start, stop = ("        let (channel, binding) = match", "        let mut client =")
        self.assertEqual(original.split(start)[1].split(stop)[0], observed.split(start)[1].split(stop)[0])
        self.assertNotIn("od7_h5_connect", observed)
        quickack = overlay.files["crates/hydracache-client-hc2/src/grpc_quickack/linux.rs"]
        self.assertEqual(quickack.count("set_tcp_quickack(true)"), 1)
        self.assertIn("connect_with_connector(service_fn(move |_|", quickack)
        self.assertIn("let observation = this.frames.observe(data);", quickack)
        self.assertIn("let reader = this.observer.as_ref().map(crate::od7_h5::Reader::lock);", quickack)
        self.assertIn("reader.record(data.len(), observation.standalone, observation.skipped,", quickack)
        fixture = overlay.files["crates/hydracache-server/tests/support/imap_od7_ax42.rs"]
        self.assertIn("matches!(cfg.stage, Stage::Calibration | Stage::Observation)", fixture)
        self.assertIn("!cfg.arm_a.marked && cfg.arm_b.marked", fixture)

    def test_runtime_keeps_clock_and_writes_only_marked_stage(self):
        overlay = Overlay(ROOT)
        runtime(overlay)
        self.assertIn("libc::CLOCK_MONOTONIC", overlay.files["runtime.rs"])
        self.assertIn("if h4_prime::block().is_some()", overlay.files["runtime.rs"])
        self.assertIn("if message.target && h4_prime::block().is_some()", overlay.files["runtime.rs"])


class EvidenceTests(unittest.TestCase):
    def test_full_request_with_ordered_prefix_and_decode(self):
        detail = {
            "strict_ordered_ack_carrier_is_successor": True,
            "first_covering_prior_ack": {"clock_ns": [20, 25]},
            "carrier_relation": "contains_successor_request_range",
            "prior_tx_prefix_completed_ns": [14, 19],
            "reply_tx_prefix_completed_ns": [27, 30], "decode_ns": 31,
        }
        successor = {"tx_prefix_completed_ns": [20, 25]}
        self.assertTrue(strict_full(detail, successor))
        self.assertFalse(strict_full(detail, {}))
        self.assertFalse(strict_full(detail, {"tx_prefix_completed_ns": [26, 30]}))
        self.assertFalse(strict_full({**detail, "decode_ns": 30}, successor))
        self.assertFalse(strict_full({**detail, "prior_tx_prefix_completed_ns": [18, 21]}, successor))
        self.assertFalse(strict_full({**detail, "carrier_relation": "contains_successor_request_terminal_byte"}, successor))
        self.assertFalse(strict_full({**detail, "carrier_relation": "pure_ack"}, successor))

    def setUp(self):
        self.source = h5.Socket(100, {"socket": 1, "client": False,
                                     "local": "127.0.0.1:34000", "peer": "127.0.0.1:34001"})
        self.frame_a = {"event": "frame", "frame": 1, "plain_hi": 13, "lo": 10, "hi": 23,
                        "length": 4, "ty": 8, "window_increment_nonzero": True}
        self.frame_b = {"event": "frame", "frame": 2, "plain_hi": 26, "lo": 23, "hi": 36,
                        "length": 4, "ty": 8, "window_increment_nonzero": True}
        self.source.add(self.frame_a)
        self.source.add(self.frame_b)
        self.source.add({"event": "io", "write": True, "lo": 0, "hi": 36, "began_ns": 3, "mono_ns": 8})
        self.read = {"plain_lo": 0, "plain_hi": 26, "observed_ns": 30,
                     "call": {"lo_ns": 30, "hi_ns": 34, "succeeded": True}}

    def test_window_read_maps_two_frames_and_preserves_wire_calls(self):
        out = delivery.PortTrace()
        peer = delivery.PortTrace()
        out.origin, peer.origin = 100, 200
        out.payload = [((4, 5), 100, 23), ((6, 8), 123, 13)]
        peer.ack = [((35, 40), 136, 200, 0)]
        out.build(peer)
        shape, frames = read_shape(self.source, frame_index(self.source), self.read)
        self.assertEqual(shape, "eligible")
        witness = window_witness(self.source, frames, out, self.read)
        self.assertEqual(witness["status"], "resolved")
        self.assertEqual(witness["frame_ordinals"], [1, 2])
        self.assertEqual(witness["tx_prefix_ns"], [6, 8])
        self.assertEqual(witness["call_to_ack_ns"], [1, 10])
        self.assertEqual(witness["first_covering_ack"]["carried_bytes"], 0)

    def test_window_read_distinguishes_split_mixed_zero_and_shared_tls(self):
        self.assertEqual(read_shape(self.source, frame_index(self.source), {**self.read, "plain_lo": 1})[0],
                         "partial_frame")
        self.assertEqual(read_shape(self.source, frame_index(self.source), {**self.read, "plain_hi": 8})[0],
                         "partial_frame")
        self.frame_b["ty"] = 0
        self.assertEqual(read_shape(self.source, frame_index(self.source), self.read)[0], "mixed_frames")
        self.assertEqual(read_shape(self.source, frame_index(self.source), {**self.read, "plain_lo": 13})[0],
                         "no_window_update")
        self.frame_b["ty"] = 8
        self.frame_b["window_increment_nonzero"] = False
        self.assertEqual(read_shape(self.source, frame_index(self.source), self.read)[0], "invalid_window_update")
        self.frame_b["lo"] = 10
        frame_index(self.source)
        read = {**self.read, "plain_hi": 13}
        self.assertEqual(window_witness(self.source, [self.frame_a], None, read)["reason"],
                         "shared_or_incomplete_tls_range")

    def test_nearest_ranks_use_all_attempts_in_cohort(self):
        self.assertEqual(rank([]), {"n": 0, "over_40ms": 0, "p99_9_ns": None, "p99_99_ns": None})
        self.assertEqual(rank(range(1, 10_001)), {"n": 10000, "over_40ms": 0, "p99_9_ns": 9990, "p99_99_ns": 9999})

    def test_ack_and_option_call_brackets(self):
        call = {"lo_ns": 10, "hi_ns": 12}
        self.assertEqual(ack_relative({"clock_ns": [8, 9]}, call), "before_call")
        self.assertEqual(ack_relative({"clock_ns": [13, 14]}, call), "after_call")
        self.assertEqual(ack_relative({"clock_ns": [12, 14]}, call), "indeterminate")

    def test_pause_follows_write_to_tx_even_with_fast_ack(self):
        ack = {"clock_ns": [10, 12]}
        witness = [{"status": "resolved", "first_covering_ack": ack}]
        detail = {"status": "resolved", "first_covering_prior_ack": ack,
                  "reply_final_tx_ns": [13, 14], "reply_tx_prefix_completed_ns": [PAUSE_NS + 1, PAUSE_NS + 3],
                  "final_write_to_final_tx_ns": [3, 5],
                  "final_write_completed_to_prior_ack_ns": [1, 2]}
        self.assertEqual(pause_attribution({**detail, "final_write_to_tx_prefix_ns": [PAUSE_NS, PAUSE_NS + 1]},
                                           witness), "at_least_25ms")
        self.assertEqual(pause_attribution({**detail, "final_write_to_tx_prefix_ns": [PAUSE_NS - 1, PAUSE_NS]},
                                           witness), "indeterminate")
        self.assertEqual(pause_attribution({**detail, "final_write_to_tx_prefix_ns": [0, PAUSE_NS - 1]},
                                           witness), "below_25ms")
        late_ack = {"clock_ns": [PAUSE_NS + 4, PAUSE_NS + 5]}
        late_witness = [{"status": "resolved", "first_covering_ack": late_ack}]
        self.assertEqual(pause_attribution({**detail, "first_covering_prior_ack": late_ack,
                                           "final_write_to_tx_prefix_ns": [PAUSE_NS, PAUSE_NS + 1]},
                                          late_witness), "at_least_25ms")


class ProtocolTests(unittest.TestCase):
    def test_calibration_shape_rejects_mixed_modes_and_unmarked_b(self):
        row = dict(schema_version=2, kind="owner_get", quickack_variant="D", stage="calibration", order="ABBA",
                   operations_per_block=1024, warmup_operations=271, network_kind="private_netns",
                   arm_a={"generator": "linux", "marked": False}, arm_b={"generator": "linux", "marked": True},
                   map_sha256="a" * 64, reference_sha256="b" * 64)
        args = SimpleNamespace(variant="D", map_sha256=row["map_sha256"], reference_sha256=row["reference_sha256"])
        self.assertEqual(validate_run(row, row, args), ("calibration", "linux", "ABBA"))
        for update in ({"arm_b": {"generator": "linux", "marked": False}},
                       {"arm_b": {"generator": "c1", "marked": True}}, {"order": "BAAB"},
                       {"operations_per_block": 12288}):
            invalid = {**row, **update}
            with self.assertRaises(ValueError):
                validate_run(invalid, invalid, args)

    def test_c1_gate_uses_whole_arm_and_fails_unknown_or_long_pause(self):
        eligible = Counter(eligible=10, successful_calls=10, ack_before_call=3, ack_after_call=7)
        empty = Counter()
        self.assertEqual(arm_gates("observation", "c1", "E", [], eligible, empty)[1], [])
        self.assertTrue(arm_gates("observation", "c1", "D", [], eligible - Counter(eligible=1), empty)[1])
        self.assertTrue(arm_gates("observation", "c1", "E", [], eligible + Counter(ack_indeterminate=1), empty)[1])
        for pause in ("indeterminate", "at_least_25ms"):
            self.assertTrue(arm_gates("observation", "c1", "E", [{"window_pause": pause}], eligible, empty)[1])
        self.assertEqual(arm_gates("calibration", "c1", "E", [], empty, empty)[1], [])

    def test_linux_tail_includes_uncertainty_and_needs_no_window_update(self):
        details = [{"block": 0, "id": index, "window_pause": "indeterminate",
                    "strict_class": "excluded", "fixture_latency_ns": {"schedule_to_reply": 10}}
                   for index in range(49_152)]
        for row in details[-24:]:
            row["strict_class"] = "potentially_strict"
        details[-1]["strict_class"] = "strict"
        summary, stops = arm_gates("observation", "linux", "C", details, Counter(), Counter())
        self.assertEqual(stops, [])
        self.assertEqual(summary["strict_tail"]["categories"], {"strict": 1, "potentially_strict": 23, "excluded": 467})
        details[-25]["strict_class"] = "potentially_strict"
        self.assertEqual(arm_gates("observation", "linux", "E", details, Counter(), Counter())[1],
                         ["linux_strict_ack_upper_bound_exceeds_24_of_491"])
        self.assertIn("missing_required_observer_witness",
                      arm_gates("observation", "linux", "C", details, Counter(), Counter(missing_stage=1))[1])

    def test_native_link_rejects_wrong_successor_and_reversed_socket_claim(self):
        poll = {"endpoint": 0, "generation": 75001, "correlation": 9, "successor_id": 1}
        stage_names = ("client_poll", "client_decode", "server_ready", "server_dispatch",
                       "server_dispatch_done", "server_reply_poll")
        row = {"block": 0, "owner_slot": 0, "endpoint_slot": 0, "generation": 75001, "correlation": 9,
               "generator_pid": 31, "member_pid": 32, "stages_ns": dict.fromkeys(stage_names, 11),
               "next_poll": [12, [0, 2], [75001, 10]]}
        with self.assertRaisesRegex(ValueError, "poll successors disagree"):
            native_identity(row, poll, {}, None, 31, {0: 32})
        row.update(next_poll=None, request={"sender_pid": 31, "local": "127.0.0.1:40101", "peer": "127.0.0.1:40100"},
                   reply={"sender_pid": 32, "local": "127.0.0.1:40100", "peer": "127.0.0.1:40102"})
        with self.assertRaisesRegex(ValueError, "sockets/PIDs"):
            native_identity(row, {**poll, "successor_id": None}, {}, None, 31, {0: 32})

    def test_baseline_b_keeps_all_tail_categories_without_treatment_thresholds(self):
        details = [{"block": 0, "id": index, "window_pause": "at_least_25ms",
                    "strict_class": "strict", "carrier_relation": "contains_successor_request_range",
                    "outstanding_class": "previous_reply_data",
                    "fixture_latency_ns": {"schedule_to_reply": 10}} for index in range(49_152)]
        for generator in ("c1", "linux"):
            result, stops = arm_gates("observation", generator, "B", details, Counter(), Counter())
            self.assertEqual(stops, [])
            tail = result["strict_tail"]
            self.assertEqual(tail["upper_bound"], 491)
            self.assertIsNone(tail["upper_limit"])
            self.assertEqual(tail["outstanding_classes"], {"previous_reply_data": 491})


class CoverageTests(unittest.TestCase):
    def setUp(self):
        self.pair = ("127.0.0.1:50001", "127.0.0.1:50000")
        address = dict(zip(("local", "peer"), self.pair))
        self.boundaries = [(1, {**address, "block": 2, "begin": True, "reads": 9, "plain_hi": 20, "mono_ns": 10}),
                           (1, {**address, "block": 2, "begin": False, "reads": 11, "plain_hi": 40, "mono_ns": 99})]
        self.reads = [(1, {**address, "block": 2, "read_number": i, "plain_lo": lo, "plain_hi": hi,
                           "poll_began_ns": t, "observed_ns": t + 1, "mono_ns": t + 2})
                      for i, lo, hi, t in ((10, 20, 33, 30), (11, 33, 40, 84))]
        self.windows = {2: {"clock": {"bridge_before_ns": 20, "bridge_after_ns": 20,
                                    "start_lead_ns": 0, "start_mono_ns": 20},
                            "window_end_ns": 50, "elapsed_ns": 78, "window_end_observed_mono_ns": 85,
                            "drain_completed_observed_mono_ns": 98}}

    def verify(self, rows, boundaries=None, checkpoints=None):
        observation = SimpleNamespace(reads=rows, boundaries=self.boundaries if boundaries is None else boundaries,
                                      checkpoints={1: checkpoints if checkpoints is not None else {1: 9, 2: 100}})
        return verify_read_coverage(observation, 1, {self.pair}, self.windows)

    def test_deleted_first_or_last_read_fails_even_with_a_checkpoint(self):
        self.assertEqual(len(self.verify(self.reads)), 2)
        with self.assertRaisesRegex(ValueError, "ledger has a gap"):
            self.verify(self.reads[1:])
        with self.assertRaisesRegex(ValueError, "does not reach the end"):
            self.verify(self.reads[:-1])
        with self.assertRaisesRegex(ValueError, "missing marked plaintext read begin"):
            self.verify(self.reads, self.boundaries[1:])

    def test_false_window_reassignment_and_gated_timing_fail(self):
        pid, row = self.reads[0]
        with self.assertRaisesRegex(ValueError, "outside its marked generator block"):
            self.verify([(pid, {**row, "block": 1}), self.reads[1]])
        with self.assertRaisesRegex(ValueError, "foreign window"):
            self.verify([(pid, {**row, "poll_began_ns": 9}), self.reads[1]])
        pid, boundary = self.boundaries[1]
        with self.assertRaisesRegex(ValueError, "do not enclose"):
            self.verify(self.reads, [self.boundaries[0], (pid, {**boundary, "mono_ns": 97})])
        with self.assertRaisesRegex(ValueError, "do not enclose"):
            self.verify(self.reads, checkpoints={1: 9, 2: 98})

    def test_drain_before_bridge_cannot_admit_read_coverage(self):
        self.windows[2]["drain_completed_observed_mono_ns"] = 0
        with self.assertRaisesRegex(ValueError, "impossible fixture dispatch or drain time"):
            self.verify(self.reads)


class RetainedTests(unittest.TestCase):
    def test_section156_ack_witnesses_are_stricter_than_terminal_byte(self):
        ledger = ROOT / ("target/od7-pipeline-075/h56-ax42/h5-01/h56r-1-linux-instrumented-prefix-02/"
                         "delivery/delivery.jsonl.gz")
        if not ledger.is_file():
            self.skipTest("retained §156 delivery ledger not present")
        historical_strict = whole = terminal = 0
        with gzip.open(ledger, "rt", encoding="utf-8") as file:
            for line in file:
                row = json.loads(line)
                if not row["strict_ordered_ack_carrier_is_successor"]:
                    continue
                historical_strict += 1
                whole += row["carrier_relation"] == "contains_successor_request_range"
                terminal += row["carrier_relation"] == "contains_successor_request_terminal_byte"
        self.assertGreater(historical_strict, 0)
        self.assertGreater(whole, 0)
        self.assertEqual(whole + terminal, historical_strict)

    def test_section159_counter_receipt_rejects_foreign_map_and_variant(self):
        path = ROOT / ("target/od7-pipeline-075/section-159/linux/cal-01/E/calibration/"
                       "quickack-block-000-measurement.json")
        if not path.is_file():
            self.skipTest("retained §159 receipt not present")
        row = h5.load(path)
        counts = counter_receipt(path, 0, "E", row["map_sha256"], row["reference_sha256"])
        self.assertEqual(set(counts), {0, 1, 2})
        self.assertEqual(sum(slot["attempts"] for slot in counts.values()), 0)
        with self.assertRaisesRegex(ValueError, "not bound"):
            counter_receipt(path, 0, "D", row["map_sha256"], row["reference_sha256"])
        with self.assertRaisesRegex(ValueError, "not bound"):
            counter_receipt(path, 0, "E", "0" * 64, row["reference_sha256"])


def save(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


def saved_projection(root):
    clock = {"clock": "CLOCK_MONOTONIC", "boot_id": "synthetic", "time_namespace": "synthetic"}
    generator, member = 10, 11
    member_slots = [{"slot": n, "pid": member + n, "node_id": f"member-{n}"} for n in range(3)]
    processes = [{"pid": generator, "role": "generator"},
                 *[{**row, "role": "member"} for row in member_slots]]
    stamp = {"schema_version": 2, "quickack_variant": "E",
             "map_sha256": "a" * 64, "reference_sha256": "b" * 64}
    evidence = root / "evidence"
    evidence.mkdir()
    save(evidence / "run.json", {**stamp, "processes": processes, "members": member_slots,
                            "operations_per_block": 1, "stage": "observation", "network_kind": "private_netns"})
    save(evidence / "plan.json", {"placement": {"members": member_slots, "leader": member_slots[0]},
                             "slots": [{"operation": "get", "id": 0, "endpoint": 0, "owner": 0, "partitions": [0]}]})
    phase_clock = {"bridge_before_ns": 20, "bridge_after_ns": 20, "start_lead_ns": 0, "start_mono_ns": 20}
    row = {"id": 0, "endpoint_slot": 0, "issue": None, "scheduled_ns": 10, "done_ns": 96,
           "primary": {"start_ns": 15, "reply_ns": 95, "issue": None}}
    save(evidence / "block-000.json", {"index": 0, "passed": True, "arm": "B", "generator": "c1", "marked": True,
         "measurement": {"phase": {"attempts": [row], "elapsed_ns": 96}, "clock": phase_clock, "window_end_ns": 75}})
    save(evidence / "owners-block-000-measurement-poll-successors.json",
         {"schema_version": 1, "phase": "h4-ax42", "planned": 1, "passed": True, "repeated_stages": 0, "issues": [],
          "rows": [{"id": 0, "endpoint": 0, "generation": 75001, "correlation": 9, "submit_ns": 21,
                    "poll_ns": 31, "decoded_ns": 93, "done_ns": 94, "successor_id": None}]})
    save(root / "window-000-measurement.json", {"schema_version": 1, "clock_identity": clock, "block_index": 0,
         "phase": "measurement", "marked": True, "elapsed_ns": 96, "window_end_ns": 75,
         "window_end_observed_mono_ns": 99, "drain_completed_observed_mono_ns": 118, "clock": phase_clock})
    save(evidence / "cpu-block-000-measurement.json", {**stamp, "block_index": 0, "phase": "measurement",
         "generator": "c1", "passed": True, "clock": phase_clock, "elapsed_ns": 96, "window_end_ns": 75,
         "boundaries": {"before": {"read_begin_mono_ns": 18, "read_end_mono_ns": 19},
                        "window_end": {"read_begin_mono_ns": 96, "read_end_mono_ns": 98},
                        "after": {"read_begin_mono_ns": 116, "read_end_mono_ns": 117}}})
    packets = [(1, 2, 40001, 40000, 100, -1, 0, "S"),
               (3, 4, 40000, 40001, 1000, 101, 0, "S."),
               (5, 6, 40001, 40000, 101, 1001, 0, "."),
               (55, 56, 40001, 40000, 101, 1001, 10, "P."),
               (70, 71, 40000, 40001, 1001, 111, 5, "P."),
               (100, 101, 40001, 40000, 111, 1006, 0, "."),
               (105, 106, 40000, 40001, 1006, 111, 10, "P."),
               (115, 116, 40001, 40000, 111, 1016, 0, ".")]
    save(root / "tcp.json", {"valid": True, "dropped": 0, "unparsed": 0, "clock_rejected": 0,
         "clock_identity": clock, "captured": len(packets), "rows": len(packets), "maximum_bridge_width_ns": 1})
    (root / "tcp.tsv").write_text("mono_lo_ns\tmono_hi_ns\tsport\tdport\tseq\tack\tlength\tflags\n"
         + "".join("\t".join(map(str, packet)) + "\n" for packet in packets), encoding="utf-8")
    zero = dict.fromkeys(("attempts", "successes", "failures", "unbound", "skipped"), 0)
    receipts = [{"slot": n, "variant": "E", "passed": True, "before": {"window_update": zero},
                 "after": {"window_update": {**zero, "attempts": int(n == 0), "successes": int(n == 0)}}}
                for n in range(3)]
    save(evidence / "quickack-block-000-measurement.json", {**stamp, "window": "block-000-measurement",
                                                       "passed": True, "slots": receipts})
    identity = {"generation": 75001, "correlation": 9}
    client_addr, server_addr = "127.0.0.1:40001", "127.0.0.1:40000"

    def socket(client):
        local, peer = (client_addr, server_addr) if client else (server_addr, client_addr)
        return {"event": "socket", "socket": 1, "client": client, "local": local, "peer": peer, "mono_ns": 1}

    def event(write, lo, hi, t0, t1):
        return {"event": "io", "socket": 1, "write": write, "lo": lo, "hi": hi, "began_ns": t0, "mono_ns": t1}

    def stage(name, t):
        return {"event": "stage", "stage": name, "mono_ns": t, "identity": identity}

    def frame(ordinal, lo, hi, kind, length, plain_hi):
        row = {"event": "frame", "socket": 1, "frame": ordinal, "ty": kind, "length": length,
               "stream": 1, "lo": lo, "hi": hi, "plain_hi": plain_hi}
        if kind == 8:
            row["window_increment_nonzero"] = True
        return row

    def message(ordinal):
        return {"event": "message", "socket": 1, "identity": identity, "target": True,
                "first_frame": ordinal, "last_frame": ordinal}

    def process(pid, events):
        rows = [{"event": "start", "schema": 1, "pid": pid, "mono_lo_ns": 0, "mono_hi_ns": 1,
                 "clock_identity": clock}, *events,
                {"event": "checkpoint", "block": 0, "mono_ns": 125, "rows": len(events), "dropped": 0}]
        (root / f"h5-{pid}.jsonl").write_text("".join(json.dumps(item) + "\n" for item in rows), encoding="utf-8")

    def boundary(begin, hi, reads, t):
        return {"event": "window_boundary", "block": 0, "local": client_addr, "peer": server_addr,
                "begin": begin, "plain_hi": hi, "reads": reads, "mono_ns": t}

    process(generator, [socket(True), boundary(True, 0, 0, 19),
        {"event": "submit", "block": 0, "id": 0, "mono_ns": 40, "identity": identity},
        stage("client_poll", 50), frame(1, 0, 10, 0, 10, 19), message(1), event(True, 0, 10, 51, 54),
        event(False, 0, 5, 71, 74),
        {"event": "window_read", "block": 0, "local": client_addr, "peer": server_addr,
         "plain_lo": 0, "plain_hi": 13, "read_number": 1, "poll_began_ns": 73,
         "observed_ns": 75, "mono_ns": 78, "standalone": True, "skipped": 0,
         "call": {"lo_ns": 76, "hi_ns": 77, "succeeded": True}},
        event(False, 5, 15, 107, 110),
        {"event": "window_read", "block": 0, "local": client_addr, "peer": server_addr,
         "plain_lo": 13, "plain_hi": 32, "read_number": 2, "poll_began_ns": 108,
         "observed_ns": 111, "mono_ns": 111, "standalone": False, "skipped": 0, "call": None},
        stage("client_decode", 112), boundary(False, 32, 2, 120)])
    process(member, [socket(False), event(False, 0, 10, 57, 59), stage("server_ready", 60),
        stage("server_dispatch", 61), frame(1, 0, 5, 8, 4, 13), event(True, 0, 5, 65, 72),
        stage("server_dispatch_done", 80), stage("server_reply_poll", 82), frame(2, 5, 15, 0, 10, 32),
        message(2), event(True, 5, 15, 86, 88)])
    process(member + 1, [])
    process(member + 2, [])
    scope, attempt = "synthetic-scope", "synthetic-attempt"
    save(root / "attempt-receipt.json", {"scope": scope, "status": "completed", "exit_code": 0,
         "host_qdisc_unchanged": True, "attempt": {"scope": scope, "attempt_id": attempt, "profile": "instrumented"}})
    args = SimpleNamespace(diag=root, evidence=evidence, tcp=root / "tcp.tsv", tcp_meta=root / "tcp.json",
                           out=root / "replay", variant="E", scope=scope, attempt=attempt,
                           map_sha256=stamp["map_sha256"], reference_sha256=stamp["reference_sha256"])
    reseal(args)
    return args


def reseal(args):
    root = args.evidence.parent
    inputs = [*args.evidence.iterdir(), *args.diag.glob("h5-*.jsonl"), *args.diag.glob("window-*.json"),
              args.tcp, args.tcp_meta, root / "attempt-receipt.json"]
    seal = root / "export-receipt.json"
    save(seal, {"schema_version": 1, "scope": args.scope, "key": args.attempt, "area": "attempts",
                "files": {path.relative_to(root).as_posix(): {"bytes": path.stat().st_size, "sha256": h5.digest(path)}
                          for path in inputs if path.is_file()}})
    args.export_sha256 = h5.digest(seal)


@patch("observe_replay.validate_run", return_value=("observation", "c1", "B"))
class FullReplayTests(unittest.TestCase):
    def test_synthetic_projection_retry_rejects_mismatched_counter(self, _shape):
        OBSERVER.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=OBSERVER) as temporary:
            args = saved_projection(Path(temporary))
            summary = replay(args)
            self.assertEqual(summary["technical_reasons"], ["c1_requires_ten_eligible_reads_with_one_successful_call_each"])
            self.assertEqual(summary["counts"][0]["planned"], 1)
            self.assertEqual(summary["counts"][0]["window_pause_below_25ms"], 1)
            self.assertEqual(summary["marked_arm"]["ack_after_call"], 1)
            self.assertEqual(summary["schedule_to_reply"][0]["bound_window_update"]["p99_99_ns"], 85)
            receipt = args.evidence / "quickack-block-000-measurement.json"
            row = h5.load(receipt)
            row["slots"][0]["after"]["window_update"]["attempts"] = 2
            row["slots"][0]["after"]["window_update"]["successes"] = 2
            save(receipt, row)
            args.out = args.evidence.parent / "unsigned-receipt"
            with self.assertRaisesRegex(ValueError, "differs from the bound export"):
                replay(args)
            reseal(args)
            args.out = args.evidence.parent / "foreign-receipt"
            with self.assertRaisesRegex(ValueError, "receipts disagree"):
                replay(args)
            self.assertTrue((args.out / "failure.json").is_file())

    def test_swapped_attempt_and_native_correlation_rejected(self, _shape):
        OBSERVER.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=OBSERVER) as temporary:
            args = saved_projection(Path(temporary))
            args.attempt = "other-triplet"
            with self.assertRaisesRegex(ValueError, "another execution scope or attempt"):
                replay(args)
            args.attempt = "synthetic-attempt"
            path = args.evidence / "owners-block-000-measurement-poll-successors.json"
            row = h5.load(path)
            row["rows"][0]["correlation"] += 1
            save(path, row)
            reseal(args)
            args.out = args.evidence.parent / "wrong-correlation"
            with self.assertRaisesRegex(ValueError, "correlation or generator/member process disagrees"):
                replay(args)

    def test_loss_and_clock_precision_fail_before_linux_tail_assessment(self, _shape):
        OBSERVER.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=OBSERVER) as temporary:
            args = saved_projection(Path(temporary))
            meta = h5.load(args.tcp_meta)
            save(args.tcp_meta, {**meta, "dropped": 1})
            reseal(args)
            with self.assertRaisesRegex(ValueError, "TCP capture has losses"):
                replay(args)
            self.assertEqual(h5.load(args.out / "failure.json")["capture_loss"]["tcp"]["dropped"], 1)
            save(args.tcp_meta, meta)
            args.tcp.write_text(args.tcp.read_text(encoding="utf-8").replace("1\t2\t40001", "1\t10002\t40001", 1),
                                encoding="utf-8")
            reseal(args)
            args.out = args.evidence.parent / "imprecise-clock"
            with self.assertRaisesRegex(ValueError, "clock bracket exceeds"):
                replay(args)

    def test_classifier_cannot_hide_false_negative_or_invent_false_positive(self, _shape):
        OBSERVER.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=OBSERVER) as temporary:
            args = saved_projection(Path(temporary))
            log = args.diag / "h5-10.jsonl"
            original = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            receipt = args.evidence / "quickack-block-000-measurement.json"
            for kind, read_number, count in (("false_negative", 1, 0), ("false_positive", 2, 2)):
                rows = [row.copy() for row in original]
                read, = [row for row in rows if row["event"] == "window_read" and row["read_number"] == read_number]
                read["standalone"] = kind == "false_positive"
                read["call"] = {"lo_ns": 111, "hi_ns": 111, "succeeded": True} if read["standalone"] else None
                log.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
                counters = h5.load(receipt)
                counters["slots"][0]["after"]["window_update"]["attempts"] = count
                counters["slots"][0]["after"]["window_update"]["successes"] = count
                save(receipt, counters)
                reseal(args)
                args.out = args.evidence.parent / kind
                summary = replay(args)
                self.assertEqual(summary["marked_arm"][f"classifier_{kind}"], 1)
                self.assertEqual(summary["marked_arm"]["eligible_window_reads"], 1)
                self.assertIn("window_update_classifier_disagrees_with_all_marked_plaintext_reads",
                              summary["technical_reasons"])

    def test_recomputed_process_checkpoint_cannot_hide_deleted_edge_reads(self, _shape):
        OBSERVER.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=OBSERVER) as temporary:
            args = saved_projection(Path(temporary))
            log = args.diag / "h5-10.jsonl"
            original = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            for number, reason in ((1, "read ledger has a gap"), (2, "does not reach the end snapshot")):
                rows = [row.copy() for row in original if not (
                    row["event"] == "window_read" and row["read_number"] == number)]
                rows[-1]["rows"] -= 1
                log.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
                reseal(args)
                args.out = args.evidence.parent / f"omitted-{number}"
                with self.assertRaisesRegex(ValueError, reason):
                    replay(args)

    def test_window_clock_cannot_replace_the_native_measurement_or_cpu_brackets(self, _shape):
        OBSERVER.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=OBSERVER) as temporary:
            args = saved_projection(Path(temporary))
            path = args.diag / "window-000-measurement.json"
            original = h5.load(path)
            for name, changes, reason in (
                ("phase", {"phase": "warmup"}, "differs from native H4 measurement"),
                ("end", {"window_end_ns": 74}, "differs from native H4 measurement"),
                ("elapsed", {"elapsed_ns": 95}, "differs from native H4 measurement"),
                ("clock", {"clock": {**original["clock"], "bridge_after_ns": 21}}, "differs from native H4 measurement"),
                ("drain", {"drain_completed_observed_mono_ns": 0}, "impossible fixture dispatch or drain time"),
                ("sample", {"window_end_observed_mono_ns": 97}, "contradicts native CPU timing brackets"),
                ("cpu-drain", {"drain_completed_observed_mono_ns": 116}, "contradicts native CPU timing brackets"),
            ):
                with self.subTest(name=name):
                    save(path, {**original, **changes})
                    reseal(args)
                    args.out = args.evidence.parent / f"wrong-{name}"
                    with self.assertRaisesRegex(ValueError, reason):
                        replay(args)


if __name__ == "__main__":
    unittest.main()
