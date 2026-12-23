import unittest

from delivery import PortTrace, ordering, successor_packet, verify_ack


class DeliveryTests(unittest.TestCase):
    def test_ack_carrier_distinguishes_full_request_terminal_and_ambiguous_frames(self):
        request = {"ciphertext": [60, 90], "status": "resolved"}
        self.assertEqual(successor_packet({"carrier_range": [55, 95]}, request), "contains_successor_request_range")
        self.assertEqual(successor_packet({"carrier_range": [75, 95]}, request), "contains_successor_request_terminal_byte")
        self.assertEqual(successor_packet({"carrier_range": [55, 75]}, request), "overlaps_successor_without_terminal_byte")
        self.assertEqual(successor_packet({"carrier_range": [90, 95]}, request), "disjoint_from_successor_request")
        self.assertEqual(successor_packet({"carrier_range": None}, request), "pure_ack")
        self.assertEqual(successor_packet({"carrier_range": [55, 95]}, {**request, "status": "unresolved"}),
                         "ambiguous_successor_request_range")

    def test_ack_advance_checks_clock_and_keeps_raw_carrier_range(self):
        outgoing, reverse = PortTrace(), PortTrace()
        outgoing.origin, reverse.origin = 100, 500
        outgoing.payload = [((2, 3), 100, 10), ((4, 5), 120, 10), ((7, 8), 110, 10)]
        reverse.ack = [((9, 10), 120, -1, 0), ((11, 12), 130, 560, 40), ((13, 14), 130, -1, 0)]
        outgoing.build(reverse)
        self.assertEqual(outgoing.covering_tx(30), [4, 5])
        self.assertEqual(outgoing.covering_tx_prefix(30), [7, 8])
        witness = outgoing.covering_ack(30)
        self.assertEqual(witness["carrier_range"], [60, 100])
        verify_ack({"lo": 20, "hi": 30, "clock_ns": [11, 12], "carried_bytes": 40}, witness, "example")
        with self.assertRaisesRegex(ValueError, "ACK disagrees"):
            verify_ack({"clock_ns": [13, 14]}, witness, "duplicate")
        self.assertEqual(ordering([1, 2]), "first_before_second")
        self.assertEqual(ordering([-1, 2]), "overlap")


if __name__ == "__main__":
    unittest.main()
