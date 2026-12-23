import unittest

from ack import classify
from curves import count_at
from details import Event
from summary import rank


def event(k,t,key=1,ctx=b"x"*16):
    return Event(t,k,key,6,2,3,7,5,ctx,9,3,0,0)


class Tests(unittest.TestCase):
    def test_decisive_ack_before_step(self):
        owner = Event(3,1,1,6,2,3,7,5,b"z"*16,75001,1,2,0)
        rows=[(0,owner),(2,event(25,4,3)),(2,event(27,5,8)),(2,event(26,6,3)),
              (2,event(28,7,8,owner.context))]
        proof={(75001,1):dict(slot=0,context=owner.context.hex(),ack_ticket=8,ack=5,emission=7)}
        self.assertEqual(classify(rows,proof)["sdk_foreign_ack_context"],1)
        for wrong in [(2,event(26,4,3)),(2,event(26,6,3,b"k"*16)),(2,event(26,6,77))]:
            with self.assertRaises(ValueError):
                classify(rows[:3]+[wrong]+rows[4:],proof)
        with self.assertRaises(ValueError):
            classify(rows+[rows[-1]],proof)

    def test_three_queue_boundaries(self):
        sample = [[1,2,3],[2,3,4],[3,4,5],[4,5,6]]
        self.assertEqual(count_at(sample,3),
                         dict(admitted=3,before_sdk=1,waiting=1,replies=1,before_reap=1,active=3))
        self.assertEqual(count_at(sample,6)["active"],0)
        with self.assertRaises(ValueError):
            count_at([[],[0],[],[]],3)

    def test_nearest_rank(self):
        for n in (1,99,100,101,1024,12288,16324,16500,49152):
            self.assertEqual(rank(list(range(1,n+1))),(99*n+99)//100)
        self.assertIsNone(rank([]))


if __name__=="__main__":
    unittest.main()
