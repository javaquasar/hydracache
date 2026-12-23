"""Stand-free regression tests for the terminal technical receipt in §175."""
from pathlib import Path
import sys
import tempfile
import unittest
import shutil

HERE = Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent))
from stand import report
import controller as ctl

ROOT = ctl.ROOT
WORK = ROOT/'target/od7-pipeline-075/section-175'
TABLES = ROOT/'docs/testing/imap/0.75/od7-local-175/tables'


class ClosedRoster(unittest.TestCase):
    def setUp(self):
        self.plan = report.read(WORK/'full-plan.json')
        self.rows = report.read(TABLES/'records.json')
        self.index = report.read(TABLES/'independent-index.json')

    def test_decision_is_terminal_without_external_edits(self):
        out = ctl.evaluate(self.plan, self.rows, self.index)
        self.assertEqual(out,report.read(TABLES/'decision.json'))
        self.assertEqual([x['status'] for x in out['attempts']],
                         ['passed']*5+['technical_stop']+['withheld']*18)
        self.assertEqual(out['effects'],[])
        self.assertIsNone(out['next_offline_slot'])
        self.assertEqual(out['technical_stop'],'aa-b-c1-2')
        self.assertIsNone(self.rows[-1]['ranks'])
        self.assertIsNone(self.rows[-1]['rare'])

    def test_missing_receipt_or_rewrite_rejected_by_index(self):
        with self.assertRaises(ValueError):
            ctl.evaluate(self.plan, self.rows[:-1], self.index)
        self.rows[-1]['technical_failure'] = 'another reason'
        with self.assertRaises(ValueError):
            ctl.evaluate(self.plan, self.rows, self.index)

    def test_partial_cannot_advance(self):
        excess = ctl.record(self.plan,6,'7'*64,technical_failure='unissued',origin='archive')
        self.index[excess['row']['attempt_id']] = ctl.digest(excess)
        with self.assertRaises(ValueError):
            ctl.evaluate(self.plan,self.rows+[excess],self.index)

    def test_independent_anchor_and_copied_export(self):
        f = WORK/'clean-175-aa/attempts/aa-b-c1-2'
        spec = report.read(f/'passport.json')['attempt']
        ref = report.read(WORK/'tester/aa-replay-02.json')['stopped']
        prev = report.read(f.parent/'aa-e-c1-2/crosscheck.json')
        def check(folder, trusted):
            return report.initial_stop(folder,spec,self.plan,trusted,prev)
        self.assertEqual(check(f,ref)[0],self.rows[-1])
        for arg in ('archive_sha256','registration_sha256','evidence_sha256','export_sha256'):
            with self.assertRaises(ValueError):
                check(f, dict(ref, **{arg:'a'*64}))
        with self.assertRaises(ValueError):
            check(f,dict(ref,observed_leader_slot=2))
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp)/'attempts'/f.name
            shutil.copytree(f,copy)
            shutil.copy2(f.parents[1]/'plan.json',Path(tmp)/'plan.json')
            (copy/'archive/data/evidence/verdict.json').write_bytes(b'{}')
            with self.assertRaisesRegex(ValueError,'refusal file differs'):
                check(copy,ref)


if __name__ == '__main__':
    unittest.main()
