"""Regression checks for the distinction between submission and successful vote handling."""
import unittest

from decisive import decision


def sample():
    def row(time, event, slot, kind=None, src=None, dst=None, role=None, index=None):
        return dict(tag='case', relative_ns=time, event=event, slot=slot, role=role,
                    kind='MsgRequest'+kind if kind else None, term=1, source=src, target=dst,
                    reject=False, leader=0 if role else None, tick_index=index)
    return [row(-2, 'tick_call', 0, index=8),
            row(-1, 'campaign_begin', 2),
            row(0, 'vote_send_submit', 0, 'Vote', 0, 1),
            row(1, 'vote_step_begin', 1, 'Vote', 0, 1),
            row(2, 'vote_step_return', 1, 'Vote', 0, 1),
            row(3, 'vote_send_submit', 1, 'VoteResponse', 1, 0),
            row(4, 'vote_step_begin', 0, 'VoteResponse', 1, 0),
            row(5, 'vote_step_return', 0, 'VoteResponse', 1, 0),
            row(6, 'state', 0, role='leader')]


class TestDecision(unittest.TestCase):
    def test_submit_begin_return_and_leader_are_separate(self):
        r = decision(sample(), 0)
        self.assertEqual([r[k] for k in ('VoteResponse_send_submit_ns','VoteResponse_step_begin_ns',
                                         'VoteResponse_step_return_ns','leader_seen_ns')], [3,4,5,6])

    def test_ambiguous_submission_is_not_joined(self):
        events = sample()
        with self.assertRaises(ValueError):
            decision(events+[events[2]], 0)

    def test_rejection_does_not_count_as_grant(self):
        events = sample()
        events[7]['reject'] = True
        with self.assertRaises(ValueError):
            decision(events, 0)

    def test_reversed_time_fails(self):
        events = sample()
        events[5]['relative_ns'] = 5
        with self.assertRaises(ValueError):
            decision(events, 0)


if __name__ == '__main__':
    unittest.main()
