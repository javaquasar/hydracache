"""Small controls for the post-hoc owner spacing and compact analysis."""
import unittest
from unittest.mock import Mock

from owner_gaps import distances
from section156 import assemble, transport


class Section156Tests(unittest.TestCase):
    def slots(self):
        return [dict(id=i, owner=o, endpoint=o, operation="get")
                for i, o in enumerate((2, 0, 0, 1, 2, 0))]

    def test_owner_gap_excludes_terminal_slots(self):
        self.assertEqual(distances(self.slots()), {0: 4, 1: 1, 2: 3})

    def test_slot_id_endpoint_and_operation(self):
        for field, value in (("id", 1), ("endpoint", 1), ("operation", "put")):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "invalid plan"):
                slots = self.slots()
                slots[0][field] = value
                distances(slots)

    def test_rejected_tcp_has_no_attribution(self):
        row = dict(id="linux", clock={"rejected": 1}, status="technical_stop")
        with self.assertRaisesRegex(ValueError, "missing TCP evidence"):
            transport(lambda name: {"tcp_delivery_attribution": True}, row)

    def test_wrong_closed_registry(self):
        root = Mock()
        root.__truediv__ = Mock(return_value=Mock())
        root.__truediv__.return_value.read_bytes.return_value = b'{"closed_to_further_runs":true}'
        with self.assertRaisesRegex(ValueError, "closed .* registry"):
            assemble(root)

    def test_tcp_tail_cannot_change_arm(self):
        summary = {"arms": {"A": {"metrics": {"schedule_to_reply": {
            "strict_rank_tail": {"rows": 491, "outstanding": {"previous_reply_data": 491}}}}}}}

        def read(name):
            if name.endswith("tail-summary.json"):
                return summary
            return {"A": {"unresolved": {"n": 491}}}

        with self.assertRaisesRegex(ValueError, "class mismatch"):
            transport(read, dict(id="c1", clock={"rejected": 0}))


if __name__ == "__main__":
    unittest.main()
