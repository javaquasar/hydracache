"""Exercise the admission boundary independently of the generator."""
import unittest

import driver


class Admission(unittest.TestCase):
    def setUp(self):
        self.specs=[]
        self.rows=[]
        self.archives={}
        self.doc={"cases":self.specs}
        self.report=dict(rows=self.rows,off_off_passed=4,registration_sha256="plan")
        for i,mode in enumerate(driver.MODES):
            t=str(i)
            order=([driver.ORDER[0]]+driver.ORDER+driver.ORDER[::-1])[i]
            r=dict(tag=t,mode=mode,order=order)
            self.specs.append(r)
            if i>=5:
                self.rows.append(dict(r,status="unissued"))
                continue
            self.archives[t]=t
            window=[dict(slot=j,written=0,attempted=0,dropped=0) for j in range(3)]
            windows=[dict(index=j,arm=arm,on=False,measurement_present=True,members=[dict(z) for z in window])
                     for j,arm in enumerate(order)]
            obs=dict(tag=t,sha256=t,mode=mode,status="complete",windows=windows,verified_baseline_absence=i==0)
            self.rows.append(dict(r,archive_sha256=t,status="verified",observer=obs,windows=[{}]*16,
                                  p99_passed=6,cpu={"every_process_passed":True,"aggregate_passed":True},
                                  owner_map={"problems":[]}))

    def result(self):
        return driver.decision(self.doc,"plan",self.report,self.archives)["accepted"]

    def test_pass(self):
        self.assertTrue(self.result())

    def test_wrong_registration(self):
        self.report["registration_sha256"]="other"
        with self.assertRaises(ValueError):
            self.result()

    def test_replaced_archive(self):
        self.archives["2"]="different"
        with self.assertRaises(ValueError):
            self.result()

    def test_no_receipt(self):
        self.rows[1]["observer"]["windows"][3]["members"].pop()
        self.assertFalse(self.result())

    def test_enabled_on_AA(self):
        self.rows[2]["observer"]["windows"][6]["members"][1]["written"]=1
        self.assertFalse(self.result())

    def test_baseline_gap(self):
        self.rows[0]["windows"].pop()
        self.assertFalse(self.result())

    def test_cpu_aggregate_is_insufficient(self):
        self.rows[3]["cpu"]["every_process_passed"]=False
        self.assertFalse(self.result())

    def test_not_six(self):
        self.rows[4]["p99_passed"]=5
        self.assertFalse(self.result())

    def test_stop(self):
        self.rows[1]["status"]="technical_stop"
        self.assertFalse(self.result())

    def test_reordered(self):
        self.rows[2],self.rows[1]=self.rows[1],self.rows[2]
        with self.assertRaises(ValueError):
            self.result()

    def test_on_already_issued(self):
        self.rows[-1]["status"]="verified"
        with self.assertRaises(ValueError):
            self.result()


if __name__=="__main__":
    unittest.main()
