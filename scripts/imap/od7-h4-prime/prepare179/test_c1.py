"""Offline boundary cases for the C1 draft. No server dependency."""
from copy import deepcopy
from collections import Counter
import unittest

import c1


class TestC1(unittest.TestCase):
    def test_orders(self):
        r = c1.roster()
        self.assertEqual(len(set(x["position"] for x in r)),14)
        self.assertEqual("".join(x["policy"] for x in r),"BE"+"BEEBEBBE"+"BEEB")
        self.assertEqual([x["order"] for x in r[2:10:2]],list(c1.ORDERS))
        self.assertEqual(sum(len(x["order"]) for x in r),104)
        self.assertEqual(sum(len(x["order"])*x["warmup"] for x in r),100472)
        self.assertEqual(sum(len(x["order"])*x["measured"] for x in r),1581056)
        self.assertTrue(all(x["status"]=="unissued" and x["sensors"]=="off" for x in r))

    def test_clock_and_tail(self):
        self.assertEqual(c1.rank(65536),64881)
        self.assertEqual(c1.rank(65536,9999,10000),65530)
        times = [1]*65528+[24_999_999,25_000_000,39_999_999]+[40_000_000]*5
        self.assertEqual(c1.sdk_summary(times),dict(n=65536,p99_ns=1,p9999_ns=25_000_000,
                                                   ge25=7,ge40=5))
        with self.assertRaises(ValueError):
            c1.sdk_summary(times[:-1])

    def test_aa_integer(self):
        for delta in (-50001,-50000,50000,50001):
            self.assertEqual(c1.gate(1000000,1000000+delta),abs(delta)<=50000)
        for i in [True,0,1.0]:
            self.assertFalse(c1.gate(i,i))
        with self.assertRaises(ValueError):
            c1.aa({},{})

    def test_calibration_scope(self):
        rows = c1.controls()
        self.assertFalse(c1.estimate(rows)["execution_authorized"])
        for bad in [rows[:1],rows*2,rows[::-1],[rows[0],rows[0]]]:
            with self.assertRaises(ValueError):
                c1.estimate(bad)
        for key,val in [("payload_bytes",128),("payload_bytes",4096.0),("map","wrong"),
                        ("passed",False),("raw",0),("temp",True),("raw",4096*c1.MIB//96+1)]:
            bad = deepcopy(rows)
            bad[0][key] = val
            with self.assertRaises(ValueError):
                c1.estimate(bad)

    def test_limits(self):
        for key,diff in [("elapsed_ns",1),("drain_ns",1),("free",-1),("mem",-1)]:
            x = c1.controls()
            self.assertEqual(c1.estimate(x)["protected_bytes"],64*c1.MIB)
            x[-1][key] += diff
            with self.assertRaises(ValueError):
                c1.estimate(x)

    def test_stops(self):
        for fault,issued,unissued in [(None,14,0),("technical",1,12),("forecast",1,12),
                                      ("repeatability",6,7)]:
            result = c1.exercise(fault)
            status = Counter(result["state"].values())
            self.assertEqual((status["model_only"],status["unissued"]),(issued,unissued))
            self.assertFalse(result["execution_authorized"])
            self.assertEqual(result["issued"],0)
            self.assertIsNone(result["measured_effect"])
        self.assertEqual(c1.exercise("repeatability")["model_pairs"],{"E":4})

    def test_native_guards(self):
        c = c1.frozen_planner()
        slots,plans,_ = c1.archived_inputs(c)
        record = c1.expected(c,c1.roster()[2],slots,plans)
        block = record["contracts"][1]["block"]
        self.assertIsNone(block["dispatch"]["rate"])
        self.assertEqual(block["dispatch"]["limit"],1)
        self.assertEqual(record["measurement"],plans[16384][0])
        for key,val in [("payload_bytes",128),("rate",1745.18),("limit",4),("mode","paced"),
                        ("observation_sensors",None),("label","B"),("limit",True)]:
            wrong = deepcopy(record)
            wrong["contracts"][1]["block"]["dispatch"][key]=val
            with self.assertRaises(ValueError):
                c.equal(wrong,record,key)
        for key,val in [("measurement",plans[12288][0]),("value_sha256","0"*64),
                        ("execution_authorized",True),("policy","E")]:
            with self.assertRaises(ValueError):
                c.equal(record|{key:val},record,key)


if __name__=="__main__":
    unittest.main(verbosity=2)
