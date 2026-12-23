import unittest

from od7_h6_path import INTERVALS, plan_cycle, plan_tail, read_index_path


def send(kind, source, target, time):
    return ("send_started", kind, source, target, time, "")


class ReadIndexPathTests(unittest.TestCase):
    def setUp(self):
        # The leader timestamps use a different origin from those of the owner.
        self.forward = send("MsgReadIndex", 2, 1, 120)
        self.reply = send("MsgReadIndexResp", 1, 2, 10_400)
        self.heartbeat = send("MsgHeartbeat", 1, 2, 10_100)
        self.marks = [self.reply, send("MsgHeartbeat", 1, 0, 10_125), self.forward,
                      self.heartbeat, send("MsgHeartbeat", 1, 2, 10_150)]

    def test_exact_follower_partition_with_repeated_and_unreturned_heartbeat(self):
        result = read_index_path(720, 620, self.marks, 2, 1)
        self.assertEqual([result[name] for name in INTERVALS], [20, 300, 300])
        self.assertEqual(result["heartbeat_starts_by_target"], {2: 2, 0: 1})
        self.assertEqual(result["repeated_heartbeat_starts"], 1)
        self.assertEqual(result["heartbeat_response_starts_by_source"], {})

    def test_no_follower_intervals_for_leader_with_only_one_heartbeat_response(self):
        marks = [self.heartbeat, send("MsgHeartbeatResponse", 2, 1, 9_000)]
        result = read_index_path(10_600, 500, marks, 1, 1)
        self.assertEqual(result["read_index_ns"], 500)
        self.assertNotIn(INTERVALS[0], result)
        self.assertEqual(result["heartbeat_response_starts_by_source"], {2: 1})

    def test_rejects_missing_or_duplicate_forward_reply_or_heartbeat(self):
        for marks in ([self.reply, self.heartbeat], [self.forward, self.heartbeat],
                      [self.forward, self.reply], [*self.marks, self.forward], [*self.marks, self.reply]):
            with self.subTest(marks=marks), self.assertRaisesRegex(ValueError, "requires one forward"):
                read_index_path(720, 620, marks, 2, 1)

    def test_rejects_foreign_owner_and_wrong_heartbeat_leader(self):
        marks = [send("MsgReadIndex", 0, 1, 120), self.heartbeat, self.reply]
        with self.assertRaisesRegex(ValueError, "different owner"):
            read_index_path(720, 620, marks, 2, 1)
        marks = [self.forward, send("MsgHeartbeat", 0, 2, 10_100), self.reply]
        with self.assertRaisesRegex(ValueError, "heartbeat direction"):
            read_index_path(720, 620, marks, 2, 1)

    def test_rejects_negative_or_zero_interval(self):
        for done, elapsed in ((419, 319), (420, 320), (720, 600)):
            with self.subTest(done=done, elapsed=elapsed), self.assertRaisesRegex(ValueError, "must be positive"):
                read_index_path(done, elapsed, self.marks, 2, 1)

    def test_period_repetition_and_block_terminal_next_planned_id(self):
        slots = [{"id": i, "owner": owner, "partitions": [partition]}
                 for i, (owner, partition) in enumerate([(0, 11), (1, 7), (0, 6)] * 2)]
        distances, cycle = plan_cycle(slots, 3)
        self.assertEqual(distances, [2, 3, 1, 2, None, None])
        self.assertEqual(cycle["assignment_comparisons"], 3)
        self.assertEqual(cycle["owner_partition_assignment_mismatches"], 0)
        self.assertEqual(cycle["nonterminal_distance_comparisons"], 1)
        self.assertEqual(cycle["nonterminal_distance_mismatches"], 0)
        tail = [{"block": block, "id": i, "slot": slots[i]["owner"]}
                for block, i in [(1, 5), (2, 5), (2, 4), (7, 0)]]
        self.assertEqual(plan_tail(tail, slots, distances), [
            {"slot": 0, "partition": 6, "next_planned_same_owner_id_delta": None, "ids": 2},
            {"slot": 0, "partition": 11, "next_planned_same_owner_id_delta": 2, "ids": 1},
            {"slot": 1, "partition": 7, "next_planned_same_owner_id_delta": None, "ids": 1},
        ])
        slots[4]["partitions"] = [12]
        _, cycle = plan_cycle(slots, 3)
        self.assertEqual(cycle["owner_partition_assignment_mismatches"], 1)


if __name__ == "__main__":
    unittest.main()
