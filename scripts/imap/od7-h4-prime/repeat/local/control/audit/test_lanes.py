from random import Random
from unittest import TestCase

from lanes import DISPATCH, DONE, POLL, envelope, overlap, spans, window


def marks(stamps):
    return [dict(event=e,server_mono_ns=t,slot=0,fields=["75001","5"]) for e,t in stamps]


class LanesTest(TestCase):
    def test_existing_chain_and_reject_missing_done(self):
        self.assertEqual(spans(marks([(DISPATCH,1),(DONE,4),(POLL,5)]),0),[(75001,1,4)])
        with self.assertRaisesRegex(ValueError,"missing dispatch_done"):
            spans(marks([(DISPATCH,1),(POLL,5)]),0)

    def test_reject_duplicate_and_inverted_done(self):
        for labels in ([(DISPATCH,1),(DONE,4),(DONE,4),(POLL,5)],
                       [(DISPATCH,1),(DONE,6),(POLL,5)]):
            with self.assertRaisesRegex(ValueError,"invalid dispatch_done"):
                spans(marks(labels),0)

    def test_overlap_excludes_touching_intervals(self):
        self.assertEqual(overlap([(1,1,5),(1,5,8),(2,6,9)]),
                         {"concurrent_peak":2,"overlapping_pairs":1})

    def test_busy_and_sum_distinguish_overlapping_spans(self):
        row = window([(1,1,8),(1,4,9)],0,10)
        self.assertEqual(row["duration_sum_ns"],12)
        self.assertEqual(row["busy_union_ns"],8)
        self.assertEqual(row["longest_idle_ns"],1)

    def test_envelopes_match_every_small_integer_shift(self):
        random = Random(163)
        for _ in range(500):
            iv = [(1,a,a+random.randint(1,18)) for a in random.sample(range(1,90),10)]
            a = random.randint(0,40)
            b = random.randint(a+1,60)
            lo = random.randint(0,20)
            hi = lo+random.randint(10,45)
            candidates = [window(iv,a+k,b+k) for k in range(lo,hi+1)]
            expected = {key:[min(x[key] for x in candidates),max(x[key] for x in candidates)]
                        for key in candidates[0]}
            self.assertEqual(envelope(iv,a,b,lo,hi),dict(expected,window_ns=b-a))
