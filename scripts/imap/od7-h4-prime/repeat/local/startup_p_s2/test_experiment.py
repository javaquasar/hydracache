"""Protocol invariants with no process launches."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from collections import Counter

sys.path.insert(0,str(Path(__file__).resolve().parent))
import experiment as ex
import runner


class Matrix(unittest.TestCase):
    def setUp(self):
        self.rows=ex.cases(dict(build='diag01'))

    def test_pairs_and_order(self):
        self.assertEqual(len(self.rows),22)
        self.assertEqual(len({s['tag'] for s in self.rows}),22)
        pairs=Counter()
        for x,y in zip(self.rows[:20:2],self.rows[1:20:2]):
            self.assertEqual((x['pair'],x['delays_ms'],x['record']),(y['pair'],y['delays_ms'],y['record']))
            self.assertEqual({x['position'],y['position']},{'p','s2'})
            pairs[(x['record'],tuple(x['delays_ms']),x['position'])]+=1
        self.assertEqual(len(pairs),10)
        self.assertTrue(all(v==1 for v in pairs.values()))
        self.assertEqual([x['delays_ms'] for x in self.rows[0:16:2]],
            [[0,0,0],[400,0,0],[0,400,0],[0,0,400],[0,0,400],[0,400,0],[400,0,0],[0,0,0]])

    def test_only_local_startup_parameters(self):
        for row in self.rows:
            args=ex.command(row)
            self.assertEqual(args[args.index('--shape')+1],'startup')
            self.assertEqual(args[args.index('--family')+1],'startup')
            self.assertEqual(args[args.index('--mask')+1],'off')
            self.assertEqual('--barrier' in args,row['position']=='s2')
            self.assertEqual('--no-record' in args,not row['record'])
            self.assertEqual('--omit-member' in args,row['tag']=='u21-s2')
            self.assertEqual('--omit-tick' in args,row['tag']=='u22-s2')

    @unittest.skipUnless(sys.platform=='linux','exercise Linux-only parser')
    def test_no_workload_or_wrong_control(self):
        # Rejection must occur before looking up WSL paths or invoking the harness.
        for change in (['--family','baseline'],['--shape','full'],['--mask','both'],
                       ['--reverse'],['--no-record','--delays','400,0,0']):
            argv=ex.command(self.rows[0])[2:]+change
            with patch.object(sys,'argv',argv), patch.dict('os.environ',{},clear=True):
                with self.assertRaisesRegex(ValueError,'only local startup|no instrumentation controls'):
                    exec(runner.controller(),{'__name__':'__main__','__file__':str(runner.__file__)})

    def test_protocol_and_source_contract(self):
        self.assertEqual(ex.sha(ex.PROTOCOL),ex.PIN)
        self.assertEqual(ex.sha(runner.INPUT),runner.PIN)
        runner.controller()


if __name__=='__main__':
    unittest.main()
