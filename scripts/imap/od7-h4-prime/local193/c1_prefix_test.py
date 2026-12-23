import unittest

from c1_prefix import SIZE, validate_dispatch


class PrefixControls(unittest.TestCase):
    def setUp(self):
        slots = [dict(id=i, owner=i % 3, endpoint=i % 3, operation="get") for i in range(25)]
        self.slots = slots + [None]*(SIZE-len(slots))
        rows, releases, reaps = [], [], []
        for i in range(25):
            t = i*100
            rows.append(dict(id=i, owner_slot=i%3, endpoint_slot=i%3, scheduled_ns=t,
                             released_ns=t+2, permit_ns=t+3, worker_start_ns=t+4, key_ready_ns=t+5,
                             primary=dict(start_ns=t+6, reply_ns=t+92, issue=None),
                             done_ns=t+100, restore=None, issue=None))
            releases.append(dict(id=i, sequence=2*i, decision_ns=t+1, wake_kind="closed", wake_ns=None))
            reaps.append(dict(id=i, sequence=2*i+1, reaped_ns=t+101))
        self.ledger = dict(planned=SIZE, attempts=rows, elapsed_ns=2510, peak_active=1,
                           first_failure_id=None)
        self.dispatch = dict(releases=releases, reaps=reaps, window_end_ns=2501, active_at_window_end=0)

    def check(self):
        return validate_dispatch(self.ledger, self.dispatch, self.slots, warm_ns=500, end_ns=2500)

    def test_exact_boundaries_and_active_drain(self):
        result = self.check()
        self.assertEqual((result["warm"], result["scored"], result["drained"]), (4,20,1))
        self.dispatch.update(active_at_window_end=1, window_end_ns=2500)
        self.assertEqual(self.check(), result)

    def test_late_reap(self):
        self.ledger["attempts"][-1]["done_ns"] = 2499
        with self.assertRaisesRegex(ValueError, "before close"):
            self.check()

    def test_gap_duplicate_reorder(self):
        for other in (6, 8):
            self.ledger["attempts"][7]["id"] = other
            with self.assertRaisesRegex(ValueError, "ID gap"):
                self.check()

    def test_surplus_release_missing_reap(self):
        self.dispatch["releases"].append(dict(id=25))
        with self.assertRaisesRegex(ValueError, "surplus"):
            self.check()
        self.dispatch["releases"].pop()
        self.dispatch["reaps"].pop()
        with self.assertRaisesRegex(ValueError, "missing"):
            self.check()

    def test_early_release_without_reap(self):
        self.dispatch["reaps"][2]["reaped_ns"] += 1
        with self.assertRaisesRegex(ValueError, "scheduling"):
            self.check()

    def test_sequence_and_concurrency(self):
        self.dispatch["releases"][2]["sequence"] = 3
        with self.assertRaisesRegex(ValueError, "concurrent"):
            self.check()
        self.ledger["peak_active"] = 2
        with self.assertRaisesRegex(ValueError, "failed or concurrent"):
            self.check()

    def test_bad_owner(self):
        self.slots[2]["owner"] = 1
        with self.assertRaisesRegex(ValueError, "owner"):
            self.check()

    def test_bad_reply(self):
        self.ledger["attempts"][4]["primary"]["reply_ns"] = 501
        with self.assertRaisesRegex(ValueError, "clocks"):
            self.check()

    def test_no_permit_at_close(self):
        self.ledger["attempts"][-1]["permit_ns"] = 2500
        with self.assertRaisesRegex(ValueError, "scheduling"):
            self.check()

    def test_unfinished(self):
        self.dispatch["reaps"][-1]["reaped_ns"] = 2511
        with self.assertRaisesRegex(ValueError, "clocks"):
            self.check()


if __name__ == "__main__":
    unittest.main()
