import unittest

from report import describe, separation, tail


class ReportTests(unittest.TestCase):
    def test_nearest_rank_retains_tied_ids_and_excludes_unconfirmed(self):
        rows = [{"fixture_latency_ns": {"schedule_to_reply": 12}, "block": block, "id": offset}
                for block in (1, 0) for offset in range(49, -1, -1)]
        rows.append({"fixture_latency_ns": None, "block": 2, "id": 0})
        values, rank, worst = tail(rows, "schedule_to_reply")
        self.assertEqual((len(values), rank), (100, 99))
        self.assertEqual([(row["block"], row["id"]) for row in worst], [(1, 49)])

    def test_readiness_and_poll_keep_independent_boundaries(self):
        base = {"block": 0, "id": 3, "arm": "B", "owner_slot": 0, "owner_role": "leader",
                "partitions": [7], "outcome": "completed", "status": "resolved", "reasons": [],
                "outstanding": {"class": "previous_reply_data"}, "previous_planned_id": 0,
                "next_planned_id": 6, "previous_dispatch": {"done_ns": 100},
                "stages_ns": {"client_poll": 50, "server_ready": 75, "server_dispatch": 110,
                              "server_reply_poll": 120, "client_decode": 200},
                "next_poll": [190, [0, 9], [75001, 11]]}
        row = describe(base)
        self.assertEqual(row["server_readiness"], "ready_before_previous_done")
        self.assertEqual((row["ready_to_previous_done_ns"], row["ready_to_dispatch_ns"]), (25, 35))
        self.assertEqual((row["next_poll_id"], row["next_planned_id"]), (9, 6))
        self.assertTrue(row["next_poll_within_200us_before_decode_after_reply_poll"])
        self.assertEqual(describe({**base, "next_poll": None})["next_poll_id"], None)

    def test_order_uncertainty_remains_signed(self):
        self.assertEqual(separation([10, 23], [20, 25]), [-3, 15])
        self.assertIsNone(separation([10, 11], None))


if __name__ == "__main__":
    unittest.main()
