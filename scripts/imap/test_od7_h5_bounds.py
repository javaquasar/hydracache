import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from od7_h5_bounds import Get, analyze_session, next_poll, parse_block, read_verified


def get(id, poll, decode, dispatch, done, reply_poll):
    return Get(
        block=1, slot=0, generation=75001, id=id, correlation=id + 200,
        scheduled=poll - 20, sdk=poll - 10, poll=poll, decode=decode, reply=decode + 10,
        done=decode + 20, dispatch=dispatch, dispatch_done=done, reply_poll=reply_poll,
        read_index=0, quorum=0,
    )


class BoundsTests(unittest.TestCase):
    def test_reconstruct_both_sides_and_exact_activity_ranges(self):
        requests = [
            get(9, 100, 160, 0, 50, 55),
            get(4, 125, 189, 60, 70, 80),
            get(2, 126, 200, 72, 75, 85),
            get(5, 170, 230, 86, 90, 100),
        ]
        audit, records = analyze_session(list(reversed(requests)))
        self.assertEqual(audit["status"], "ok")
        lo, hi = audit["offset"]["lower"], audit["offset"]["upper"]
        self.assertEqual((lo, hi), (100, 105))
        self.assertEqual(audit["dispatch_adjacent_id_inversions"], 2)
        self.assertEqual(audit["dispatch_adjacent_poll_inversions"], 0)
        for i, current in enumerate(requests):
            with self.subTest(id=current.id):
                result = records[current.key]
                interval = range(lo, hi + 1)
                pre = [current.dispatch + delta - current.poll for delta in interval]
                post = [current.decode - current.reply_poll - delta for delta in interval]
                active = [any(row.dispatch + delta <= current.poll < row.dispatch_done + delta
                              for row in requests[:i]) for delta in interval]
                unfinished = [sum(row.poll < current.poll < row.dispatch_done + delta
                                  for row in requests[:i]) for delta in interval]
                waiting = [sum(row.poll < current.poll < row.dispatch + delta
                               for row in requests[:i]) for delta in interval]
                self.assertEqual(result["pre_dispatch"], [min(pre), max(pre)])
                self.assertEqual(result["post_reply_poll"], [min(post), max(post)])
                self.assertEqual(result["other_dispatch_active_at_poll"], [all(active), any(active)])
                self.assertEqual(result["prior_polled_unfinished_at_poll"], [min(unfinished), max(unfinished)])
                self.assertEqual(result["prior_polled_not_started_at_poll"], [min(waiting), max(waiting)])
        self.assertEqual(records[1, 2]["poll_to_previous_dispatch_done"], [44, 49])
        self.assertEqual(records[1, 2]["prior_polled_not_started_at_poll"], [1, 1])

    def test_closed_offset_and_no_overlap_at_previous_done(self):
        a = get(1, 100, 160, 0, 20, 60)
        b = get(2, 120, 166, 20, 35, 65)
        audit, records = analyze_session([b, a])
        self.assertEqual(audit["offset"]["width"], 0)
        self.assertEqual(records[b.key]["other_dispatch_active_at_poll"], [False, False])
        self.assertEqual(records[b.key]["poll_to_previous_dispatch_done"], [0, 0])

    def test_active_busy_time_and_wait_to_predecessor_are_distinct(self):
        a = get(1, 95, 160, 0, 10, 60)
        b = get(2, 125, 195, 40, 50, 70)
        c = get(3, 134, 200, 62, 65, 75)
        _, records = analyze_session([a, b, c])
        self.assertEqual(records[c.key]["other_dispatch_active_at_poll"], [False, False])
        self.assertEqual(records[c.key]["poll_to_previous_dispatch_done"], [11, 16])
        self.assertEqual(records[c.key]["prior_polled_not_started_at_poll"], [1, 1])

    def test_empty_offset_preserves_incompatible_id_witnesses(self):
        a = get(3, 110, 150, 0, 10, 20)
        b = get(7, 126, 155, 30, 40, 50)
        audit, records = analyze_session([a, b])
        self.assertEqual(audit["status"], "empty_offset_bounds")
        self.assertEqual(audit["offset"]["lower_witness"]["id"], 3)
        self.assertEqual(audit["offset"]["upper_witness"]["id"], 7)
        self.assertEqual(audit["offset"]["width"], -5)
        self.assertEqual(records, {})

    def test_overlapping_serial_dispatch_stops_queue_inference(self):
        a = get(1, 100, 185, 0, 30, 50)
        b = get(2, 115, 180, 20, 30, 60)
        audit, records = analyze_session([a, b])
        self.assertEqual(audit["status"], "overlapping_dispatch")
        self.assertEqual(audit["overlap_witness"]["previous_id"], 1)
        self.assertEqual(records, {})

    def test_dispatch_poll_inversion_does_not_count_an_unpolled_predecessor(self):
        a = get(1, 105, 160, 10, 30, 40)
        b = get(2, 100, 170, 35, 45, 50)
        audit, records = analyze_session([b, a])
        self.assertEqual(audit["dispatch_adjacent_poll_inversions"], 1)
        self.assertGreater(records[b.key]["poll_to_previous_dispatch_done"][0], 0)
        self.assertEqual(records[b.key]["prior_polled_unfinished_at_poll"], [0, 0])

    def test_first_later_poll_with_inclusive_clock_edge_and_decode(self):
        a = get(5, 100, 145, 0, 15, 40)
        at_lo = get(6, 140, 230, 60, 80, 90)
        at_hi = get(2, 144, 231, 91, 100, 110)
        after = get(1, 145, 260, 120, 125, 140)
        polls = [a, at_lo, at_hi, after]
        result = next_poll(a, polls, [row.poll for row in polls], 100, 104)
        self.assertEqual(result["next_poll_ambiguous_count"], 1)
        self.assertEqual(result["next_poll_first_possible_id"], 2)
        self.assertEqual(result["next_poll_first_definite_id"], 1)
        self.assertEqual(result["reply_poll_to_next_poll"], [1, 5])
        self.assertEqual(result["definite_later_polls_through_decode"], 1)
        self.assertEqual(result["decode_minus_next_poll"], 0)
        no_definite = next_poll(a, polls[:-1], [row.poll for row in polls[:-1]], 100, 104)
        self.assertTrue(no_definite["next_poll_no_definite"])
        self.assertFalse(no_definite["next_poll_no_possible"])
        absent = next_poll(a, [a], [a.poll], 100, 104)
        self.assertTrue(absent["next_poll_no_possible"])

    def test_raw_join_keeps_id_and_correlation_distinct(self):
        owner = {"id": 0, "endpoint_slot": 0, "owner_slot": 0, "issue": None,
                 "scheduled_ns": 10, "done_ns": 60,
                 "primary": {"issue": None, "start_ns": 15, "reply_ns": 55}}
        trace = {"id": 0, "generation": 75001, "correlation": 123, "invoke_submit_ns": 17,
                 "grpc_request_stream_poll_ns": 19, "grpc_decoded_response_ns": 49, "invoke_done_ns": 53}
        context = "f" * 32
        server = [dict(event=event, slot=0, server_mono_ns=time, fields=fields, context=context)
                  for event, time, fields in [
                      ("hc2_dispatch", 110, ["75001", "123"]),
                      ("hc2_dispatch_done", 127, ["75001", "123"]),
                      ("hc2_reply_grpc_poll", 130, ["75001", "123"]),
                      ("h2_get_read_index_context", 117, ["75001", "123", context]),
                      ("hc2_read_quorum", 118, ["75001", "123", "7"]),
                      ("index_done", 116, ["5"]),
                  ]]
        block = {
            "index": 1, "arm": "B", "generator": "c1", "marked": True, "passed": True,
            "measurement": {"passed": True, "phase": {"attempts": [owner]},
                            "transport": {"rows": [trace], "repeated_stages": 0, "tcp_wire": None}},
            "server_marks": {"rows": server, "scope": "process_relative_monotonic_ns", "errors": [],
                             "receipts": [{"dropped": 0}] * 3},
        }
        with patch("od7_h5_bounds.BLOCK_SIZE", 1):
            row, = parse_block(block, 1, "c1")
        self.assertEqual((row.id, row.correlation, row.read_index, row.quorum), (0, 123, 5, 7))

    def test_tampered_frozen_bytes_fail_closed(self):
        path = Path("block.json")
        original = json.dumps({"id": 9}).encode()
        sha = hashlib.sha256(original).hexdigest()
        with patch.object(Path, "read_bytes", return_value=original):
            self.assertEqual(read_verified(path, sha, len(original)), {"id": 9})
        with patch.object(Path, "read_bytes", return_value=original.replace(b"9", b"2")):
            with self.assertRaisesRegex(ValueError, "frozen input mismatch"):
                read_verified(path, sha, len(original))


if __name__ == "__main__":
    unittest.main()
