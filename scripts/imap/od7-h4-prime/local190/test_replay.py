"""Exercise the actual paired trace reader without touching primary files."""
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import replay


@unittest.skipUnless(os.environ.get("OD7_LOCAL_190_ARCHIVE"), "requires local §190 archive")
class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(os.environ["OD7_LOCAL_190_ARCHIVE"])

    def test_explicit_controls(self):
        for name, mode in [('02','hold'),('03','disk'),('04','baseline')]:
            obs=replay.analyze(self.root/name,mode)
            self.assertEqual(obs["matched_keys"],271)
            self.assertEqual(obs["full_r9_p99_ns"] is not None,mode=='baseline')

    def test_bad_trace(self):
        original=replay.grid.read
        for change in ('late','lost','missing','clock','wrong_fault','delayed_publish','false_origin','foreign_sender'):
            def read(path):
                data=original(path)
                if path.name=='trace-2.json':
                    if change=='lost':
                        data['batch']['dropped']=1
                    if change=='delayed_publish':
                        data['detector']['after_ns']=data['finish_ns']+1
                    if change=='foreign_sender':
                        data['identity']['slot']=0
                    if change=='missing':
                        data['batch']['client_rows'].pop()
                if path.name=='trace-1.json':
                    if change=='late':
                        data['observed_ns']=1
                    if change=='clock':
                        data['batch']['rows'][0]['entered_ns']=data['finish_ns']
                    if change=='wrong_fault':
                        for row in data['batch']['rows']:
                            row.update(hold_start_ns=None,hold_end_ns=None)
                if path.name=='imap-stop.json' and change=='false_origin':
                    data['source']='reserve_monitor'
                return data
            with self.subTest(case=change), patch.object(replay.grid,'read',read), self.assertRaises(ValueError):
                replay.analyze(self.root/'02','hold')

    def test_mixed_control_or_clean_claim(self):
        for name, mode in [('03','hold'),('02','disk'),('02','baseline')]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                replay.analyze(self.root/name,mode)


class GuardTests(unittest.TestCase):
    def test_exact_write_progress(self):
        before=[(1,1)]*3
        replay.check_progress([before,[(3,3)]*3],2)
        for after in [[(3,3),(3,3),(3,2)],[(2,2)]*3,[(2,2),(3,3),(3,3)]]:
            with self.assertRaises(ValueError):
                replay.check_progress([before,after],2)

    def test_reserve_gap(self):
        with patch.object(Path,'read_text',return_value='1,67108864\n2000000002,67108864\n'):
            with self.assertRaises(ValueError):
                replay.reserve_check(Path('.'),2,2000000001)

    def test_four_pairs(self):
        import aa
        arms=[{'p99_ns':value} for value in (100,105,100,95,100,100,100,106)]
        self.assertEqual([x['passed'] for x in aa.evaluate(arms)],[True,True,True,False])
        with self.assertRaises(ValueError):
            aa.evaluate(arms[:-1])
