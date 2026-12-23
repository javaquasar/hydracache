from unittest import TestCase

from queue_bound import DISPATCH, POLL, intervals, offset_bounds, peak_closed


def stamp(event, at, slot=0, generation="75001", correlation="1"):
    return dict(event=event, slot=slot, fields=[generation, correlation], server_mono_ns=at)


class QueueBoundTest(TestCase):
    def test_paired_server_spans_require_unique_boundaries(self):
        dispatch = stamp(DISPATCH, 10)
        poll = stamp(POLL, 11)
        self.assertEqual(intervals([poll, dispatch], 0), {(75001, 1): (10, 11)})
        with self.assertRaisesRegex(ValueError, "duplicate server boundary"):
            intervals([dispatch, poll, poll], 0)
        with self.assertRaisesRegex(ValueError, "missing or inverted"):
            intervals([poll], 0)
        with self.assertRaisesRegex(ValueError, "missing or inverted"):
            intervals([dispatch], 0)
        with self.assertRaisesRegex(ValueError, "missing or inverted"):
            intervals([dispatch, stamp(POLL, 9)], 0)

    def test_rejects_mixed_slot_and_generation(self):
        with self.assertRaisesRegex(ValueError, "server key or slot disagrees"):
            intervals([stamp(DISPATCH, 0, slot=1)], 0)
        with self.assertRaisesRegex(ValueError, "server key or slot disagrees"):
            intervals([stamp(DISPATCH, 0, generation="75002")], 0)

    def test_peak_counts_both_sides_of_equal_time(self):
        self.assertEqual(peak_closed([(3, 5), (5, 6), (5, 5)]), 3)
        self.assertEqual(peak_closed([(1, 2), (3, 4), (5, 6)]), 1)

    def test_offset_uses_marginals_with_different_reply_order(self):
        client = [(0, 9), (2, 8)]
        server = [(106, 108), (103, 107)]
        output = offset_bounds(client, server, 4)
        self.assertEqual(output["offset_server_minus_client_ns"], [99, 103])
        self.assertEqual(output["before_dispatch"], [0, 1])
        self.assertEqual(output["dispatch_to_poll"], [1, 2])

    def test_exact_offset_boundary(self):
        output = offset_bounds([(1, 8)], [(101, 108)], 4)
        self.assertEqual(output["offset_server_minus_client_ns"], [100, 100])
        self.assertEqual(output["before_dispatch"], [0, 0])
        self.assertEqual(output["dispatch_to_poll"], [1, 1])
        self.assertEqual(output["after_server_poll"], [0, 0])

    def test_refuses_cardinality_mismatch_instead_of_truncating(self):
        with self.assertRaisesRegex(ValueError, "unequal successful totals"):
            offset_bounds([(1, 8), (2, 9)], [(101, 108)], 4)

    def test_refuses_incompatible_clock_model(self):
        with self.assertRaisesRegex(ValueError, "empty clock-offset bound"):
            offset_bounds([(1, 8)], [(101, 109)], 4)

    def test_wider_tolerance_expands_offset_bound_explicitly(self):
        output = offset_bounds([(1, 8)], [(101, 108)], 4, tolerance=1)
        self.assertEqual(output["offset_server_minus_client_ns"], [99, 101])
