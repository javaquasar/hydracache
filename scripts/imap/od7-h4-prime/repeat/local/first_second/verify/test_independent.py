"""Synthetic edge cases for the independent reader; no acquisition is performed."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from independent import archive_metrics, balance, rank, schedule_ns, summarize


def row(ident, slot, planned, start, reply, issue=None):
    return dict(id=ident, owner_slot=slot, scheduled_ns=planned, issue=issue, restore=None,
                done_ns=reply, primary=dict(start_ns=start, reply_ns=reply, issue=None))


class IndependentTest(unittest.TestCase):
    def test_p99_uses_nearest_rank_and_id_order_for_ties(self):
        rows = [(10, ident, ident % 3) for ident in reversed(range(100))]
        self.assertEqual(rank(rows), dict(value_ns=10, id=98, slot=2, rank=99, n=100))
        self.assertIsNone(rank([]))

    def test_balance_uses_inclusive_clock_boundaries(self):
        rows = [row(0, 0, 0, 1, 5), row(1, 0, 0, 5, 6), row(2, 1, 0, 4, None),
                row(3, 2, 0, 6, 8), row(4, 2, 0, None, None)]
        result = balance(rows, 5)
        self.assertEqual(result['slots'], [
            dict(slot=0, started=2, replied=1, pending=1, oldest_ns=0),
            dict(slot=1, started=1, replied=0, pending=1, oldest_ns=1),
            dict(slot=2, started=0, replied=0, pending=0, oldest_ns=None)])
        self.assertEqual((result['started'], result['replied'], result['pending']), (3, 1, 2))

    def test_late_reply_differs_from_live_balance_and_failed_sdk_calls_rank_excluded(self):
        sec = 10**9
        rows = [row(0, 0, 0, 10, sec), row(1, 1, 1, sec+1, sec+5, issue='bad value'),
                row(2, 2, 2, 10, None)]
        releases = {0: dict(producer_release_ns=7), 1: dict(producer_release_ns=sec),
                    2: dict(producer_release_ns=None)}
        result = summarize(rows, releases, 4)
        self.assertEqual((result['planned'], result['observed'], result['successful']), (4, 3, 1))
        self.assertEqual((result['late_replies_after_1s'], result['missing_sdk_replies']), (1, 1))
        self.assertEqual(result['reply_p99']['id'], 0)
        self.assertEqual(result['producer_lag_p99']['id'], 1)
        self.assertEqual(balance(rows, sec)['pending'], 1)

    def test_schedule_second_membership_uses_strict_plan_cutoff(self):
        self.assertLess(schedule_ns(1745), 10**9)
        self.assertGreaterEqual(schedule_ns(1746), 10**9)

    def test_modified_input_rejected_before_archive_open(self):
        content = b'opaque archive copy'
        with TemporaryDirectory(dir=Path(__file__).parent) as work:
            copied = Path(work) / 'copy.tar.gz'
            copied.write_bytes(content[::-1])
            row = dict(bytes=len(content), sha256=sha256(content).hexdigest())
            with self.assertRaisesRegex(ValueError, 'registered SHA-256'):
                archive_metrics(copied, row, 163, 1)


if __name__ == '__main__':
    unittest.main()
