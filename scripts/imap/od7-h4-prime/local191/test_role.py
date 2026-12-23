import copy
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import role


class Controls(unittest.TestCase):
    def test_series_binding(self):
        names=[f'{i:02}' for i in range(9,17)]
        wrong=names[:-1]+['08']
        with patch.object(role.grid,'read',return_value=dict(names=names,order=role.ORDER)):
            with self.assertRaisesRegex(ValueError,'registration order'):
                role.verify(Path('.'),wrong)
            with self.assertRaisesRegex(ValueError,'registration order'):
                role.verify(Path('.'),names,historical=True)

    def test_equal_ids(self):
        rows = [(i, i % 3, i, 101+i, 73+i) for i in range(12)]
        arm = dict(name='a', variant='A', rate=1., all=role.describe(rows))
        same = role.compare((arm, rows), (arm, rows[1:]))
        self.assertEqual(same['matched_range'], [1,11])
        self.assertEqual(same['matched_pct']['p99'], 0)
        with self.assertRaises(ValueError):
            role.compare((arm,rows),(arm,rows[:4]+rows[5:]))

    @unittest.skipUnless(os.environ.get('OD7_ROLE_191'), 'needs captured raw tasks')
    def test_scheduler(self):
        root=Path(os.environ['OD7_ROLE_191'])
        meta=role.grid.read(root/'placement.json')
        samples=role.grid.read(root/'threads.json')
        phase=role.grid.read(root/'c1-off/phase.json')['measurement']
        origin=phase['clock']['start_mono_ns']
        obs=[(r['id'],r['owner_slot'],r['done_ns'],r['primary']['reply_ns']-r['scheduled_ns'],
              0,r['primary']['start_ns'],r['primary']['reply_ns'])
              for r in phase['ledger']['attempts'] if 2*10**9<=r['done_ns']<32*10**9]
        ok=role.scheduler(meta,samples,origin,obs)
        self.assertGreaterEqual(ok['overlap']['bins'],ok['slow']['bins'])
        for change in ['grid','client','gap','drop','order','edge']:
            test=samples.copy()
            snap=copy.deepcopy(test[100])
            test[100]=snap
            if change=='grid':
                next(t for t in snap['tasks'] if t[2]=='hydracache-grid')[4]=[7]
            elif change=='client':
                snap['tasks']=[t for t in snap['tasks'] if t[0]!=3]
            elif change=='gap':
                del test[100:109]
            elif change=='edge':
                test=[s for s in test if s['end']<origin+32_000_000_000]
            elif change=='drop':
                test=test[:-50]
            else:
                test[100]=test[101]
            with self.subTest(change=change), self.assertRaises(ValueError):
                role.scheduler(meta,test,origin,obs)

    @unittest.skipUnless(os.environ.get('OD7_ROLE_191'), 'needs captured grid')
    def test_wrong_role(self):
        root=Path(os.environ['OD7_ROLE_191'])
        role.grid.grid_identity(root,diagnostic_leader=0)
        with self.assertRaises(ValueError):
            role.grid.grid_identity(root,diagnostic_leader=2)
        with self.assertRaises(ValueError):
            role.grid.grid_identity(root)
        original=role.grid.read
        def tamper(path):
            item=original(path)
            if path.name=='role.json':
                item['diagnostic_role_sha256']=item['r11_projection_sha256']
            return item
        with patch.object(role.grid,'read',tamper), self.assertRaises(ValueError):
            role.grid.grid_identity(root,diagnostic_leader=0)

    @unittest.skipUnless(os.environ.get('OD7_ROLE_191'), 'needs captured network log')
    def test_packet_loss(self):
        root=Path(os.environ['OD7_ROLE_191'])
        role.net(root)
        with patch.object(Path,'read_text',return_value=(root/'net-end.txt').read_text().replace(
                'dropped 0','dropped 1')),self.assertRaises(ValueError):
            role.net(root)


if __name__ == '__main__':
    unittest.main()
