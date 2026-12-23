import unittest

from staged import neighboring_ids, post_share, readiness


class StagedTests(unittest.TestCase):
    def test_ready_wait_decomposes_at_previous_dispatch_completion(self):
        before = readiness(100, 120, 130)
        self.assertEqual(before["class"], "ready_before_previous_done")
        self.assertEqual(before["ready_to_dispatch_ns"], 30)
        self.assertEqual(before["ready_wait_before_previous_done_ns"], 20)
        self.assertEqual(before["dispatch_after_ready_and_previous_done_ns"], 10)
        after = readiness(120, 100, 130)
        self.assertEqual(after["class"], "ready_after_previous_done")
        self.assertEqual(after["ready_wait_before_previous_done_ns"], 0)
        self.assertEqual(after["dispatch_after_ready_and_previous_done_ns"], 10)

    def test_order_and_absent_predecessor_cannot_prove_ready_wait(self):
        for ready, prior, dispatch, label in (
            (100, None, 130, "without_measured_predecessor"),
            (130, 100, 120, "incompatible_order"),
            (100, 130, 120, "incompatible_order"),
            (None, 100, 120, "unresolved"),
        ):
            result = readiness(ready, prior, dispatch)
            self.assertEqual(result["class"], label)
            self.assertIsNone(result["ready_wait_before_previous_done_ns"])

    def test_majority_compares_same_id_and_keeps_unjoined_out(self):
        def row(post, status="stage_joined"):
            return {"fixture_latency_ns": {"schedule_to_reply": 100}, "reply_poll_to_decode_ns": post,
                    "status": status}

        result = post_share([row(50), row(51), row(None, "unresolved")], "schedule_to_reply")
        self.assertEqual(result["joined"], 2)
        self.assertEqual(result["post_majority"], 1)
        self.assertEqual(result["post_fraction_ppm"]["max"], 510_000)

    def test_signed_poll_steps_and_last_poll_are_kept(self):
        rows = [
            {"id": 8, "next_planned_id": 21, "next_poll": (9, (0, 7), (75001, 2))},
            {"id": 7, "next_planned_id": None, "next_poll": None},
        ]
        result = neighboring_ids(rows, "next")
        self.assertEqual(result["actual_signed_id_steps"], {-1: 1})
        self.assertEqual(result["planned_signed_id_steps"], {13: 1})
        self.assertEqual(result["no_actual_in_block"], 1)
        self.assertEqual(result["matching_ids"], 0)


if __name__ == "__main__":
    unittest.main()
