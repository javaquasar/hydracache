"""Offline boundary, matching and rotation controls."""
import unittest
from episodes196 import paired, parts, percentile, EV, read
from joint196 import summary


class StageChecks(unittest.TestCase):
    def test_decision_is_after_prior_reap_not_prior_call(self):
        m=read(EV/"block-001/c1-off/phase.json")["measurement"]
        i=17116
        row=m["ledger"]["attempts"][i]
        prior=m["dispatch"]["reaps"][i-1]["reaped_ns"]
        decision=m["dispatch"]["releases"][i]["decision_ns"]
        v=parts(row,prior,decision)
        self.assertEqual(v[:3],(26008,12750443,114))
        self.assertEqual(sum(v),14497348)
        self.assertEqual(v[-1],1664159)
        for j in (i,i-2):
            with self.assertRaisesRegex(ValueError,"stage order"):
                parts(row,m["dispatch"]["reaps"][j]["reaped_ns"],decision)
        with self.assertRaisesRegex(ValueError,"stage order"):
            parts(row,decision,prior)

    def test_drop_union_on_shared_ids(self):
        def sample(n):
            return (0,0,0,0,0,0,0,n)
        a={1:sample(5000000),2:sample(5000001),3:sample(6),4:sample(7)}
        b={1:sample(7),2:sample(8),3:sample(5000001),5:sample(5)}
        result=paired(a,b)
        self.assertEqual(result["common"]["first"]["count"],3)
        self.assertEqual(result["without_over5"]["first"]["count"],1)
        self.assertEqual(result["trimmed_delta"]["net_ns"],7-5000000)
        self.assertEqual(result["all_delta"]["net_ns"],7+8-5000000-6)

    def test_rank_and_missing_data(self):
        self.assertEqual(percentile(list(range(1,101)),99),99)
        self.assertEqual(percentile(list(range(1,102)),99),100)
        with self.assertRaisesRegex(ValueError,"rank"):
            percentile([],99)

    def test_rotated_client_label(self):
        b=dict(block=1,seconds=[dict(second=i,n=10,stages={k:{"median":100 if i==30 else 1}
                        for k in ("prior_reap","worker","call")}) for i in range(1,31)])
        r=summary(b,[30])
        self.assertTrue(r["both_higher"])
        self.assertEqual(r["both_higher_rotations"],1)
        self.assertFalse(summary(b,[1])["both_higher"])
        for bad in ([1,1],[0],[31],[]):
            with self.assertRaisesRegex(ValueError,"invalid labels"):
                summary(b,bad)


if __name__=="__main__":
    unittest.main()
