"""Verify failure semantics without a live workload."""
import io
from copy import deepcopy
from pathlib import Path
import tarfile
import tempfile
import unittest

from local_audit import members, p99, paced_windows, raw_rows, server_window, sha, verify_ids, verify_joins
from compare import compare


class ArchiveTests(unittest.TestCase):
    def make_archive(self, path, rows):
        with tarfile.open(path, "w:gz") as archive:
            for name, body in rows:
                member = tarfile.TarInfo(name)
                member.size = len(body)
                archive.addfile(member, io.BytesIO(body))

    def test_hashes_complete_and_exact(self):
        with tempfile.TemporaryDirectory() as work:
            for index, digest in enumerate((sha(b"ok"), sha(b"changed"))):
                path = Path(work) / f"{index}.tar.gz"
                self.make_archive(path, [("receipt.json", b"ok"),
                                        ("SHA256SUMS", f"{digest}  receipt.json\n".encode())])
                if index == 0:
                    self.assertEqual(members(path), ({"receipt.json": b"ok"}, 1))
                else:
                    with self.assertRaisesRegex(ValueError, "archive checksum"):
                        members(path)

    def test_duplicated_archive_member(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "duplicate.tar.gz"
            self.make_archive(path, [("receipt.json", b"a"), ("Receipt.json", b"b")])
            with self.assertRaisesRegex(ValueError, "duplicate"):
                members(path)

    def test_members_cannot_escape(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "parent.tar.gz"
            self.make_archive(path, [("../outside", b"none")])
            with self.assertRaisesRegex(ValueError, "unsafe"):
                members(path)

    def test_nearest_rank_uses_ceiling(self):
        self.assertEqual(p99(range(1, 100)), 99)
        self.assertEqual(p99(range(1, 101)), 99)
        self.assertEqual(p99(range(1, 102)), 100)


class EventTests(unittest.TestCase):
    def setUp(self):
        ctx = "c" * 32
        self.ids = {119: dict(id=119, generation=75001, correlation=51)}
        invoke = ["75001", "51"]
        events = [("hc2_dispatch", invoke), ("index_done", ["1"]),
                  ("h2_get_read_index_context", invoke + [ctx]), ("hc2_read_quorum", invoke + ["4"]),
                  ("owner_read", ["true"]), ("hc2_dispatch_done", invoke), ("hc2_reply_enqueued", invoke),
                  ("hc2_reply_grpc_poll", invoke)]
        self.rows = [dict(slot=0, context=ctx, event=event, fields=fields, server_mono_ns=i)
                     for i, (event, fields) in enumerate(events)]

    def test_proof(self):
        self.assertEqual(verify_joins(self.rows, self.ids), 1)

    def test_missing_event(self):
        with self.assertRaisesRegex(ValueError, "missing server event"):
            verify_joins(self.rows[:-1], self.ids)

    def test_missing_quorum_event(self):
        with self.assertRaisesRegex(ValueError, "missing server event"):
            verify_joins([r for r in self.rows if r["event"] != "hc2_read_quorum"], self.ids)

    def test_duplicate_event(self):
        with self.assertRaisesRegex(ValueError, "duplicate server event"):
            verify_joins(self.rows + self.rows[-1:], self.ids)

    def test_substituted_role(self):
        with self.assertRaisesRegex(ValueError, "unknown or missing"):
            verify_joins([dict(self.rows[0], slot=1)] + self.rows[1:], self.ids)

    def test_substituted_generation(self):
        source = dict(rows=[dict(self.ids[119], generation=75002)], repeated_stages=0)
        with self.assertRaisesRegex(ValueError, "wrong generation"):
            verify_ids(dict(transport=None, request_identities=source), {119: {"endpoint_slot": 0}},
                       "server", set(), None)

    def test_markup_when_off(self):
        with self.assertRaisesRegex(ValueError, "mask and SDK"):
            verify_ids(dict(transport={}, request_identities=None), {}, "off", set(), None)

    def test_falsified_epoch(self):
        block = dict(server_marks=None, server_off={"Ok": dict(epoch=5, unchanged=True,
                     expected_total_file_bytes=[0, 0, 0],
                     receipts=[dict(total_file_bytes=0, written=0, dropped=0)] * 3)})
        self.assertEqual(server_window(block, False, {}, 4, [0, 0, 0], [b""] * 3)[0], 5)
        with self.assertRaisesRegex(ValueError, "epoch"):
            server_window(block, False, {}, 3, [0, 0, 0], [b""] * 3)

    def test_raw_parser_retains_unexported_type_in_counts(self):
        row = b"10\tstep\t" + b"0" * 32 + b"\t1\n"
        self.assertEqual(raw_rows(row, 2), ([], {"step": 1}))
        with self.assertRaisesRegex(ValueError, "truncated"):
            raw_rows(row[:-1], 2)

    def test_loss_of_unexported_event_affects_raw_counter(self):
        body = b"10\tstep\t" + b"0" * 32 + b"\t1\n"
        mark = dict(epoch=2, errors=[], rows=[],
                    receipts=[dict(total_file_bytes=len(body), written=2, dropped=0)] * 3)
        with self.assertRaisesRegex(ValueError, "raw row count"):
            server_window(dict(server_marks=mark, server_off=None), True, {}, 0, [0] * 3, [body] * 3)


class CompareTests(unittest.TestCase):
    def setUp(self):
        self.control = dict(mode="legacy", mask="both", order="ABBABAAB", shape="full",
                            owner_map_sha256="same", plans={"same": {}}, measured=98_304,
                            warmup=8192, qualification=False, status="verified", tag="legacy",
                            build={"harness_sha256":"same"}, overlay_sha256="same", family="buffer",
                            six_p99={"all":{"reply_from_sdk":dict(a_p99_ns=100, b_p99_ns=200,
                                                                count_per_arm=49_152)}},
                            cpu_ticks={"A":{"generator":1000}, "B":{"generator":1000}})
        self.candidate = dict(deepcopy(self.control), mode="buffered", tag="buffered")

    def test_matching_order_and_inclusive_bound(self):
        self.candidate["six_p99"]["all"]["reply_from_sdk"]["a_p99_ns"] = 105
        self.candidate["six_p99"]["all"]["reply_from_sdk"]["b_p99_ns"] = 211
        result = compare(self.control, self.candidate)["arms"]
        self.assertTrue(result["A"]["p99"]["all/reply_from_sdk"]["within_5_percent"])
        self.assertFalse(result["B"]["p99"]["all/reply_from_sdk"]["within_5_percent"])

    def test_changed_plan_rejected(self):
        self.candidate["plans"]["another"] = {}
        with self.assertRaisesRegex(ValueError, "different registered inputs"):
            compare(self.control, self.candidate)


class ClockTests(unittest.TestCase):
    def test_already_due_has_no_wake(self):
        release = dict(id=0, deadline_mono_ns=100, decision_mono_ns=103, producer_release_mono_ns=105,
                       wake_kind="already_due", wake_mono_ns=None, wake_ns=None)
        window = dict(releases=[release], reaps=[dict(id=0, sequence=0, reaped_ns=8)],
                      timer=dict(error=None, producer_terminal="completed", thread=dict(affinity=[4])),
                      clock=dict(start_mono_ns=100), window_end_ns=7)
        ops = {0: dict(scheduled_ns=0, done_ns=6)}
        self.assertEqual(paced_windows(window, ops, 1745.185762579507), 1)
        release["decision_mono_ns"] = 99
        with self.assertRaisesRegex(ValueError, "release or drain ordering"):
            paced_windows(window, ops, 1745.185762579507)


if __name__ == "__main__":
    unittest.main()
