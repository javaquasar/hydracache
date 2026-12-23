import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ack
from ack_packets import Direction, Packet
from ack_replay import private_observer
from ack_stream import decode, streams


def row(ident, stamp, *, block=0, generation=75001, duration=100):
    return dict(block=block, id=ident, arm="B", slot=0, generation=generation,
                poll_ns=stamp, scheduled=0, reply=duration)


def link():
    return {
        "successor_status": "bound", "generation": 75001, "successor_generation": 75001,
        "outstanding": "previous_reply_data", "outstanding_range": [3, 10],
        "carrier_relation": "contains_successor_request_range", "status": "resolved", "reasons": [],
        "successor_poll_ns": 10, "decode_ns": 50,
        "successor_request": {"status": "resolved", "range": [2, 5],
                              "tx": {"prefix_packet_row": 14, "prefix_clock_ns": [20, 21]}},
        "reply": {"final_write_ns": [11, 12], "tx": {"range_start_ns": [30, 31], "prefix_clock_ns": [32, 33]}},
        "prior_prefix_tx": {"prefix_clock_ns": [7, 8]},
        "prior_covering_ack": {"packet_row": 14, "clock_ns": [20, 21],
                               "ack_range": [3, 11], "carrier_range": [2, 5]},
    }


class AckTests(unittest.TestCase):
    def setUp(self):
        self.observer = private_observer()

    def test_strict_same_packet_or_strict_temporal_order(self):
        proof = link()
        self.assertEqual(ack.evaluate(proof), ("strict", []))
        proof["successor_request"]["tx"] = {"prefix_packet_row": 13, "prefix_clock_ns": [17, 18]}
        self.assertEqual(ack.evaluate(proof), ("strict", []))

    def test_equal_brackets_different_packets_are_unknown(self):
        proof = link()
        proof["successor_request"]["tx"]["prefix_packet_row"] = 13
        self.assertEqual(ack.evaluate(proof), ("unknown", ["successor_prefix_before_or_same_ack_event_unproved"]))

    def test_intervals_touching_other_boundary_or_reverse(self):
        for field, stamp, reason in (
                ("poll", 20, "successor_poll_before_prefix_tx_unproved"),
                ("poll", 25, "successor_poll_before_prefix_tx_unproved"),
                ("write", [15, 20], "reply_write_before_ack_unproved"),
                ("reply_start", [21, 22], "ack_before_reply_tx_unproved"),
                ("decode", 33, "reply_prefix_before_decode_unproved")):
            with self.subTest(field=field, stamp=stamp):
                proof = link()
                if field in {"poll", "decode"}:
                    proof["successor_poll_ns" if field == "poll" else "decode_ns"] = stamp
                elif field == "write":
                    proof["reply"]["final_write_ns"] = stamp
                else:
                    proof["reply"]["tx"]["range_start_ns"] = stamp
                outcome, reasons = ack.evaluate(proof)
                self.assertEqual(outcome, "unknown")
                self.assertIn(reason, reasons)

    def test_truncated_coverage_and_wide_clock(self):
        proof = link()
        proof["prior_covering_ack"].update(carrier_range=[3, 5], ack_range=[3, 9], clock_ns=[20, 10_021])
        outcome, reasons = ack.evaluate(proof)
        self.assertEqual(outcome, "unknown")
        self.assertIn("no_full_successor_range_in_covering_ack", reasons)
        self.assertIn("ack_does_not_cover_prior_prefix", reasons)
        self.assertIn("missing_or_wide_tcp_clock", reasons)

    def test_actual_successor_is_neither_plan_id_nor_across_block(self):
        rows = [row(3, 10), row(2, 20), row(1, 25), row(0, 30, block=1)]
        result = ack.successors(rows)
        self.assertEqual(result[0, 3], ("bound", rows[1]))
        self.assertEqual(result[0, 1], ("terminal", None))
        self.assertEqual(result[1, 0], ("terminal", None))

    def test_tied_poll_marks_both_sides(self):
        rows = [row(0, 10), row(1, 20), row(2, 20), row(3, 30), row(4, 40)]
        found = ack.successors(rows)
        self.assertEqual([status for status, _ in found.values()],
                         ["tied_next_poll", "tied_poll", "tied_poll", "bound", "terminal"])
        proof = link()
        proof["successor_status"] = "tied_next_poll"
        self.assertEqual(ack.evaluate(proof), ("unknown", ["tied_next_poll"]))

    def test_generation_break_and_lost_poll(self):
        proof = link()
        proof["successor_generation"] += 1
        self.assertEqual(ack.evaluate(proof), ("unknown", ["generation_break"]))
        with self.assertRaisesRegex(ValueError, "generation changed"):
            ack.successors([row(0, 10), row(1, 20, generation=75002)])
        with self.assertRaisesRegex(ValueError, "lost or duplicate"):
            ack.successors([row(0, 10), row(1, None)])

    def test_rank_tie_and_lost_id(self):
        rows = [row(2, 22), row(0, 12, duration=80), row(1, 21)]
        with patch.object(ack, "TAIL_START", 2), patch.object(ack, "TAIL_SIZE", 1):
            tail, cutoff = ack.rank(rows)
            self.assertEqual([r["id"] for r in tail], [2])
            self.assertEqual(cutoff["id"], 1)
            self.assertEqual(ack.latency(tail[0]), ack.latency(cutoff))
            for corrupted in (rows[:2], [rows[0], rows[0], rows[1]]):
                with self.assertRaisesRegex(ValueError, "denominator"):
                    ack.rank(corrupted)

    def test_packet_prefix_and_ack_event_link(self):
        outbound = [Packet(1, 1, 1, 100, -1, 0, "S"),
                    Packet(3, 10, 11, 101, 501, 2, "."), Packet(5, 17, 18, 103, 502, 3, ".")]
        inbound = [Packet(2, 2, 2, 500, 101, 0, "S."),
                   Packet(4, 12, 13, 501, 103, 1, "."), Packet(6, 20, 21, 502, 106, 0, ".")]
        tx = Direction(outbound, inbound, self.observer.h5.ByteCoverage)
        reply = Direction(inbound, outbound, self.observer.h5.ByteCoverage)
        self.assertEqual(tx.tx(5)["prefix_packet_row"], 5)
        self.assertEqual(reply.covering_ack(1)["packet_row"], 5)
        self.assertEqual(tx.range_start(2, 5), [17, 18])
        outbound[1] = Packet(3, 17, 18, 101, 501, 2, ".")
        ambiguous = Direction(outbound, inbound, self.observer.h5.ByteCoverage)
        self.assertIsNone(ambiguous.tx(5)["prefix_packet_row"])
        missing = Direction([outbound[0], outbound[2]], inbound, self.observer.h5.ByteCoverage)
        self.assertIsNone(missing.tx(5)["prefix_clock_ns"])
        self.assertIsNone(missing.range_start(1, 5))

    def test_failed_or_shared_tls_binding(self):
        proof = link()
        proof["successor_request"].update(status="unresolved", reasons=["shared_tls_record"])
        self.assertEqual(ack.evaluate(proof), ("unknown", ["shared_tls_record"]))
        for carrier in ("pure_ack", "disjoint_from_successor_request", "contains_successor_request_terminal_byte"):
            rejected = copy.deepcopy(proof)
            rejected["carrier_relation"] = carrier
            self.assertEqual(ack.evaluate(rejected), ("excluded", [carrier]))

    def test_capture_packet_loss_and_observer_loss_stop(self):
        with patch.object(self.observer.h5, "load", return_value={"valid": True, "dropped": 1,
                                                                 "unparsed": 0, "clock_rejected": 0}):
            with self.assertRaisesRegex(ValueError, "TCP capture has losses"):
                self.observer.projection_clock(Path("missing-projection"), Path("unused"))
        clock = {"clock": "CLOCK_MONOTONIC", "boot_id": "test", "time_namespace": "test"}
        start = {"event": "start", "schema": 1, "mono_lo_ns": 0, "mono_hi_ns": 1,
                 "clock_identity": clock, "pid": 7}
        checkpoint = {"event": "checkpoint", "block": 0, "mono_ns": 4, "rows": 1, "dropped": 0}
        for records in ([start, checkpoint], [start, dict(checkpoint, rows=0, dropped=1)], [start]):
            with self.subTest(records=records), patch.object(
                    Path, "open", return_value=io.StringIO("\n".join(map(json.dumps, records)))):
                with self.assertRaisesRegex(ValueError, "capture loss|no acknowledged"):
                    self.observer.h5_read_process(Path("h5-7.jsonl"), clock)

    def test_compact_stream_roundtrip_drop_reorder_substitute(self):
        root = Path(__file__).resolve().parents[4] / "target/od7-pipeline-075/section-180/ack"
        with tempfile.TemporaryDirectory(dir=root) as folder:
            out = Path(folder)
            columns, identity = ("id", "value"), {"attempt": 1}
            values = [{"id": 0, "value": 21}, {"id": 1, "value": 31}]
            restored, _ = streams(out, "test", columns, values, identity)
            self.assertEqual(restored, values)
            path, manifest = out / "test-compact.jsonl", out / "test-schema.json"
            for text in ("[0,21]\n", "[1,31]\n[0,21]\n", "[0,21]\n[1,30]\n", "[0,21]\n[1]\n"):
                with self.subTest(text=text):
                    path.write_text(text, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "lost, reordered or replaced|row width"):
                        list(decode(path, manifest, columns, 2, identity))


if __name__ == "__main__":
    unittest.main(verbosity=2)
