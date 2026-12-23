"""Negative controls for the raw calibration joins."""
from collections import defaultdict
import unittest

from details import Event, selected, wake_pairs, http_links, signature, inspect


def mark(k,t,n=1,conn=0,ctx=b"x"*16,ticket=1,term=5,index=3):
    return Event(t,k,ticket,33,1,2,term,index,ctx,n,conn,0,0)


class Tests(unittest.TestCase):
    def test_selected(self):
        parts = [mark(34,i,i,0 if i==1 else 7) for i in [1,3,7,8,9]]
        self.assertIsNotNone(selected(parts))
        self.assertIsNone(selected(parts+[mark(34,3,4,8)]))
        self.assertIsNone(selected(parts[:-1]+[mark(34,9,9,8)]))
        self.assertIsNone(selected(parts[:-1]+[mark(34,7,9,7)]))
        self.assertIsNone(selected(parts[1:]))

    def test_wake(self):
        seq = [mark(23,1),mark(18,3),mark(19,5),mark(17,8,2)]
        self.assertEqual(list(wake_pairs(seq)),[("ordered",3)])
        self.assertEqual(list(wake_pairs(seq+[mark(19,6)])),[("multiple_wakes",None)])
        self.assertEqual(list(wake_pairs(seq[:2]+[mark(19,2),seq[3]])),[("unordered",None)])
        self.assertEqual(list(wake_pairs(seq[:2]+[mark(19,4,2),seq[3]])),[("no_wake",None)])
        self.assertIsNone(list(wake_pairs(seq[:-1]))[0][1])

    def test_headers(self):
        def match(sub,env):
            x,y = defaultdict(list),defaultdict(list)
            for req in sub:
                x[signature(req)].append((0,req))
            y[signature(env)].append((2,env))
            return sum(first is not None for first,last in http_links(x,y))
        sub = mark(22,3)
        self.assertEqual(match([sub],mark(25,4)),1)
        self.assertEqual(match([sub,mark(22,7)],mark(25,4)),0)
        self.assertEqual(match([sub],mark(25,2)),0)
        self.assertEqual(match([sub],mark(25,6,ctx=b"y"*16)),0)
        self.assertEqual(match([sub],mark(25,4,term=4)),0)

    def test_ack_and_release(self):
        groups = defaultdict(list)
        row = dict(generation=75001,correlation=23,id=0)
        groups[0,1] = [Event(4,1,1,33,1,2,5,3,b"x"*16,75001,23,2,0),mark(2,9)]
        groups[0,2] = [Event(7,31,2,33,1,2,5,3,b"x"*16,3,4,5,0),mark(32,9,ticket=2)]
        groups[0,3] = [mark(33,8,ticket=3)]
        groups[2,4] = [mark(27,5,9,5,ctx=b"y"*16,ticket=4),mark(28,6,ticket=4)]
        groups[2,5] = [mark(25,4,9,ctx=b"y"*16,ticket=5)]
        def linked():
            return inspect(groups,1,dict(recorded=[row]))[1][0]["status"]
        self.assertEqual(linked(),"bound")
        groups[2,5] = [mark(25,4,9,ticket=5)]
        self.assertEqual(linked(),"local_proof_only")
        groups[2,4][1] = mark(28,4,ticket=4)
        self.assertEqual(linked(),"incomplete")
        groups[2,4][1] = mark(28,6,ticket=4,index=8)
        self.assertEqual(linked(),"incomplete")


if __name__=="__main__":
    unittest.main()
