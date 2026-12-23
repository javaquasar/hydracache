import io
import json
import os
from pathlib import Path
import tempfile
import unittest

from analyze import ByteCoverage, Direction, Packet, Socket, activity, analyze, compatible, poll_neighbors, transfer


CLOCK = {"clock": "CLOCK_MONOTONIC", "boot_id": "same-boot", "time_namespace": "time:[99]"}


def socket(client=False, pid=2):
    local, peer = "127.0.0.1:22001", "127.0.0.1:30001"
    return Socket(pid, {"socket": 1, "client": client,
                        "local": peer if client else local, "peer": local if client else peer})


def frame(number, lo, hi, ty=0, size=47):
    return {"event": "frame", "socket": 1, "mono_ns": 1,
            "frame": number, "lo": lo, "hi": hi, "ty": ty, "flags": 0,
            "stream": 1 if ty == 0 else 0, "length": size}


def message(first=1, last=1, correlation=1):
    return {"event": "message", "socket": 1, "mono_ns": 1, "first_frame": first, "last_frame": last,
            "identity": {"generation": 75001, "correlation": correlation}, "target": True}


def event_io(write, lo, hi, began, end):
    return {"event": "io", "socket": 1, "write": write, "lo": lo, "hi": hi,
            "began_ns": began, "mono_ns": end}


class AnalyzerTests(unittest.TestCase):
    def test_out_of_order_packets_keep_terminal_and_full_prefix_witnesses_separate(self):
        coverage = ByteCoverage([(0, 3, (11, 12)), (5, 12, (13, 14)), (3, 5, (20, 25))])
        self.assertEqual(coverage.boundary(3, prefix=True), [11, 12])
        self.assertEqual(coverage.boundary(5), [20, 25])
        self.assertEqual(coverage.boundary(12), [13, 14])
        self.assertEqual(coverage.boundary(12, prefix=True), [20, 25])
        self.assertIsNone(coverage.boundary(13, prefix=True))

    def test_duplicate_and_overlap_keep_first_packet_and_maximum_prefix_bounds(self):
        coverage = ByteCoverage([(0, 4, (1, 15)), (2, 8, (10, 11)), (0, 4, (17, 18)),
                                 (6, 12, (20, 23)), (9, 12, (30, 31))])
        self.assertEqual(coverage.boundary(4), [1, 15])
        self.assertEqual(coverage.boundary(8), [10, 11])
        self.assertEqual(coverage.boundary(8, prefix=True), [10, 15])
        self.assertEqual(coverage.boundary(12), [20, 23])
        self.assertEqual(coverage.boundary(12, prefix=True), [20, 23])

    def test_lost_segment_stops_prefix_even_if_terminal_packet_and_ack_exist(self):
        source, peer = socket(), socket(client=True, pid=1)
        source.add(frame(1, 20, 30))
        source.add(event_io(True, 0, 30, 1, 2))
        peer.add(event_io(False, 0, 30, 14, 15))
        source.prepare()
        peer.prepare()
        sent = [Packet(3, 4, 22001, 30001, 100, -1, 10, 'P.'),
                Packet(5, 6, 22001, 30001, 120, -1, 10, 'P.')]
        ack = [Packet(12, 13, 30001, 22001, -1, 130, 0, '.')]
        direction = Direction(sent, ack, 100)
        row = transfer(source, peer, message(), {source.ports: direction})
        self.assertEqual(row["first_tx_covering_ns"], [5, 6])
        self.assertEqual(row["first_covering_ack"]["hi"], 30)
        self.assertIsNone(row["tx_prefix_completed_ns"])
        self.assertEqual(row["reasons"], ["missing_tx_prefix"])

    def test_ack_before_gap_closes_fails_complete_prefix_causality(self):
        source, peer = socket(), socket(client=True, pid=1)
        source.add(frame(1, 20, 30))
        source.add(event_io(True, 0, 30, 1, 2))
        peer.add(event_io(False, 0, 30, 14, 15))
        source.prepare()
        peer.prepare()
        sent = [Packet(3, 4, 22001, 30001, 100, -1, 10, 'P.'),
                Packet(5, 6, 22001, 30001, 120, -1, 10, 'P.'),
                Packet(10, 11, 22001, 30001, 110, -1, 10, 'P.')]
        early = Direction(sent, [Packet(7, 8, 30001, 22001, -1, 130, 0, '.')], 100)
        row = transfer(source, peer, message(), {source.ports: early})
        self.assertEqual(row["first_tx_covering_ns"], [5, 6])
        self.assertEqual(row["tx_prefix_completed_ns"], [10, 11])
        self.assertEqual(row["reasons"], ["incompatible_tx_prefix_ack_clocks"])
        late = Direction(sent, [Packet(12, 13, 30001, 22001, -1, 130, 0, '.')], 100)
        self.assertEqual(transfer(source, peer, message(), {source.ports: late})["status"], "resolved")

    def test_partial_writes_reads_wraparound_and_missing_ack(self):
        source, peer = socket(), socket(client=True, pid=1)
        source.add(frame(1, 10, 30))
        for row in (event_io(True, 0, 15, 5, 6), event_io(True, 15, 30, 7, 9)):
            source.add(row)
        for row in (event_io(False, 0, 20, 7, 10), event_io(False, 20, 30, 10, 11)):
            peer.add(row)
        source.prepare()
        peer.prepare()
        orig = 0xfffffff8
        packet = Packet(7, 8, 22001, 30001, orig, -1, 30, "P.")
        ack1 = Packet(9, 10, 30001, 22001, -1, (orig + 29) & 0xffffffff, 0, ".")
        ack2 = Packet(12, 13, 30001, 22001, -1, (orig + 30) & 0xffffffff, 0, ".")
        wire = Direction([packet], [ack1, ack2], orig)
        row = transfer(source, peer, message(), {source.ports: wire})
        self.assertEqual(row["status"], "resolved")
        self.assertEqual(row["write"][1]["lo"], 15)
        self.assertEqual(row["read"][1]["lo"], 20)
        self.assertEqual(row["first_covering_ack"]["clock_ns"], [12, 13])
        no_ack = Direction([packet], [ack1], orig)
        self.assertIn("missing_ack", transfer(source, peer, message(), {source.ports: no_ack})["reasons"])

    def test_standalone_mixed_unknown_and_previous_identity(self):
        flow = socket()
        flow.add(frame(1, 10, 30, ty=8, size=4))
        flow.prepare()
        self.assertEqual(activity(flow, 10, 30, None)["class"], "standalone_window_update")
        self.assertEqual(activity(flow, 30, 30, None)["class"], "no_outstanding_bytes")
        self.assertEqual(activity(flow, 11, 30, None)["class"], "unresolved")
        flow.add(frame(2, 10, 30))
        flow.prepare()
        self.assertEqual(activity(flow, 10, 30, None)["class"], "mixed_frames")
        data = socket()
        data.add(frame(1, 10, 30))
        data.add(message())
        data.prepare()
        self.assertEqual(activity(data, 10, 30, (75001, 1))["class"], "previous_reply_data")
        self.assertEqual(activity(data, 10, 30, (75001, 7))["class"], "unresolved")
        data.add(frame(2, 10, 30, ty=200))
        data.prepare()
        self.assertEqual(activity(data, 10, 30, (75001, 1))["class"], "unresolved")

    def test_last_poll_never_borrows_a_successor_from_the_next_block(self):
        submits = {(0, 1): {"generation": 75001, "correlation": 2},
                   (0, 2): {"generation": 75001, "correlation": 1},
                   (1, 0): {"generation": 75001, "correlation": 3}}
        stages = {(1, "client_poll", (75001, correlation)): 100 + correlation for correlation in (1, 2, 3)}
        joined = poll_neighbors(submits, stages, 1)
        self.assertEqual(joined[0, 2][1][1], (0, 1))
        self.assertIsNone(joined[0, 1][1])
        self.assertIsNone(joined[1, 0][0])

    def test_equal_poll_times_make_both_adjacent_edges_ambiguous(self):
        generation = 75001
        submits = {(0, index): {"generation": generation, "correlation": index + 1} for index in range(4)}
        stages = {(1, "client_poll", (generation, index + 1)): poll
                  for index, poll in enumerate((100, 200, 200, 300))}
        self.assertEqual(poll_neighbors(submits, stages, 1), dict.fromkeys(submits, (None, None)))

    def test_same_poll_times_in_different_generations_keep_unique_neighbors(self):
        submits = {(0, index): {"generation": generation, "correlation": correlation}
                   for index, (generation, correlation) in enumerate(((75001, 1), (75002, 1), (75001, 2), (75002, 2)))}
        stages = {(1, "client_poll", (submit["generation"], submit["correlation"])): 100 * submit["correlation"]
                  for submit in submits.values()}
        self.assertEqual(poll_neighbors(submits, stages, 1), {
            (0, 0): (None, (200, (0, 2), (75001, 2))),
            (0, 1): (None, (200, (0, 3), (75002, 2))),
            (0, 2): ((100, (0, 0), (75001, 1)), None),
            (0, 3): ((100, (0, 1), (75002, 1)), None),
        })

    def test_incompatible_clocks(self):
        self.assertTrue(compatible(CLOCK, dict(CLOCK)))
        self.assertFalse(compatible(CLOCK, {**CLOCK, "time_namespace": "time:[98]"}))
        self.assertFalse(compatible(CLOCK, {**CLOCK, "boot_id": "another-boot"}))

    def test_registered_join_retains_rows_and_refuses_duplicate_submits(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("OD7_H5_TEST_TMP")) as temporary:
            root = Path(temporary)
            fixture, diag = root / "evidence", root / "diag"
            fixture.mkdir()
            diag.mkdir()

            def save(path, data):
                path.write_text(json.dumps(data), encoding="utf-8")

            save(fixture / "run.json", {"operations_per_block": 1, "members": [{"slot": 0, "node_id": "m"}], "processes": [
                {"pid": 1, "role": "generator"}, {"pid": 2, "slot": 0, "role": "member"}]})
            save(fixture / "plan.json", {"placement": {"leader": {"node_id": "m"}, "members": [{"node_id": "m"}]}, "slots": [
                {"id": 0, "operation": "get", "partitions": [23], "endpoint": 0, "owner": 0}]})
            save(fixture / "block-000.json", {"index": 0, "arm": "A", "generator": "linux",
                "marked": False, "passed": True, "measurement": {"phase": {"attempts": [
                    {"id": 0, "endpoint_slot": 0, "issue": None, "done_ns": 11, "scheduled_ns": 0,
                     "primary": {"issue": None, "start_ns": 1, "reply_ns": 10}}]}}})
            save(diag / "window-000-measurement.json", {"clock_identity": CLOCK, "block_index": 0,
                "clock": {"bridge_before_ns": 1, "bridge_after_ns": 2, "start_lead_ns": 0, "start_mono_ns": 1}})
            save(root / "tcp.json", {"valid": True, "dropped": 0, "clock_identity": CLOCK})
            tcp = root / "tcp.tsv"
            tcp.write_text("mono_lo_ns\tmono_hi_ns\tsport\tdport\tseq\tack\tlength\tflags\n", encoding="utf-8")
            submit = {"event": "submit", "mono_ns": 3, "block": 0, "id": 0, "generation": 75001, "correlation": 2}

            def capture(pid, rows):
                start = {"pid": pid, "event": "start", "schema": 1, "mono_lo_ns": 1, "mono_hi_ns": 2, "clock_identity": CLOCK}
                checkpoint = {"event": "checkpoint", "rows": len(rows), "dropped": 0, "block": 0, "mono_ns": 100}
                (diag / f"h5-{pid}.jsonl").write_text("\n".join(json.dumps(row) for row in [start, *rows, checkpoint]), encoding="utf-8")

            capture(1, [submit])
            capture(2, [])
            ledger = io.StringIO()
            receipt = analyze(diag, fixture, tcp, root / "tcp.json", ledger)
            row = json.loads(ledger.getvalue())
            self.assertEqual((row["id"], row["outcome"], row["status"]), (0, "completed", "unresolved"))
            self.assertIsNone(row["next_poll"])
            self.assertEqual(receipt["expected_gets"], 1)
            capture(1, [submit, submit])
            with self.assertRaisesRegex(ValueError, "duplicate GET correlation"):
                analyze(diag, fixture, tcp, root / "tcp.json", io.StringIO())


if __name__ == "__main__":
    unittest.main()
