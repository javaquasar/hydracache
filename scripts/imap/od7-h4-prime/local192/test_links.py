import copy
import csv
import gzip
import json
from pathlib import Path
import unittest

import h6_tail as h
import runtime


class TestArchive(unittest.TestCase):
    def setUp(self):
        meta=next(r for r in h.common.inputs()['runs'] if r['label']=='C1')
        self.fixture=meta['fixture']
        with gzip.open(meta['ledger']['name']) as f:
            self.r=json.loads(next(f))
        with gzip.open(h.H/'stages-02/C1-follower.csv.gz','rt') as f:
            self.v={k:int(v) for k,v in next(csv.DictReader(f)).items()}

    def test_exact_stages(self):
        v=h.reconstruct(self.r,self.fixture,self.v)
        self.assertEqual(v['schedule'],sum(v[k] for k in h.PARTS))
        self.assertEqual(v['http_pair'],v['forward_http_lo']+v['response_http_hi'])

    def test_substitutions(self):
        for failure in ('context','ack','stage','identity','clock','health','generation','epoch'):
            r=copy.deepcopy(self.r)
            v=self.v.copy()
            if failure=='context':
                r['causal_path'][3]['context']='alien'
            elif failure=='ack':
                r['decisive_ack']['id']+=1
            elif failure=='stage':
                v['http_pair']+=1
            elif failure=='identity':
                r['fixture_run_sha256']='other'
            elif failure=='clock':
                r['causal_path'][0]['ns']+=1
            elif failure=='health':
                r['health_probe_overlap_with_wait']['owner'][0]['overlap_ns']=-1
            else:
                r[failure]+=1
            with self.subTest(case=failure),self.assertRaises(ValueError):
                h.reconstruct(r,self.fixture,v)

    def test_donors(self):
        r=h.reconstruct(self.r,self.fixture,self.v)
        other=dict(r,slot=2)
        with self.assertRaises(ValueError):
            h.matched([r],[other]*10,False)
        with self.assertRaises(ValueError):
            h.matched([r],[r]*4,True)

    def test_counters(self):
        a=next(x for x in json.loads((h.D.parent/'c1/timeline-01.json').read_bytes())['attempts']
               if x['attempt']=='11')
        root=runtime.OLD/'unpacked/11'
        samples=json.loads((root/'threads.json').read_bytes())
        meta=json.loads((root/'placement.json').read_bytes())
        z=a['phase_origin_ns']
        ref=runtime.join(a,samples,z,meta)
        self.assertEqual(len(ref['seconds']),30)
        for series,origin,ctl in [(samples,z+1,meta),(samples,z,dict(meta,leader=0)),
                                  (samples[120:],z,meta)]:
            with self.assertRaises(ValueError):
                runtime.join(a,series,origin,ctl)


if __name__=='__main__':
    unittest.main()
