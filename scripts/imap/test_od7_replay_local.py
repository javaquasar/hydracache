"""Negative controls for the local H3 evidence reader."""

from itertools import chain
import unittest

from od7_replay_local import check_cell, check_schedule


class TestReplay(unittest.TestCase):
    def setUp(self):
        self.cell = dict(family="read", endpoint="owner", load_point="util_50", payload_bytes=128,
                         saturation_ops_per_sec=200, saturation_concurrency=1, offered_ops_per_sec=100,
                         samples=10_000, member_p99_us=900)
        self.rows = [dict(id=i, owner=i % 3, client=i % 3, confirmed=True,
                          scheduled_ns=i * 10_000_000, released_ns=i * 10_000_000 + 1,
                          sdk_ns=i * 10_000_000 + 2,
                          completed_ns=i * 10_000_000 + (900_000 if i < 9900 else 5_000_000))
                     for i in range(10_000)]

    def test_rank_and_negative_controls(self):
        self.assertEqual(check_cell(self.rows, self.cell), {"rows": 10_000, "p99_us": 900})
        for reason, changes in (("role", {"client": 2}), ("clock", {"sdk_ns": 0}),
                                ("refusal", {"confirmed": False}), ("sequence", {"id": 1})):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                check_cell(chain([self.rows[0] | changes], self.rows[1:]), self.cell)
        with self.assertRaisesRegex(ValueError, "count"):
            check_cell(self.rows[:-1], self.cell)
        with self.assertRaisesRegex(ValueError, "rank or units"):
            check_cell(self.rows, self.cell | {"member_p99_us": 900_000})
        with self.assertRaisesRegex(ValueError, "cell"):
            check_cell(self.rows, self.cell | {"endpoint": "non_owner"})

    def test_incomplete_or_corrupt_schedule(self):
        row = dict(family="bulk_group", route="owner", id=0, client=0, owner=0, restore=False,
                   keys=[f"od7-75007-{i}" for i in range(16)],
                   partitions=[i // 2 for i in range(16)])
        for reason, changes in (("incomplete", {}), ("width", {"keys": ["x"] * 16}),
                                ("bulk order", {"partitions": list(range(16))}),
                                ("restore", {"restore": True}), ("role", {"client": 1})):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                check_schedule([row | changes])


if __name__ == "__main__":
    unittest.main()
