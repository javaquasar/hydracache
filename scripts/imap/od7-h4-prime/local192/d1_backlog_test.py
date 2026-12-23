import tempfile
from pathlib import Path
import unittest
from hashlib import sha256

from d1_backlog import episodes, reconstruct, verify_manifest


class BacklogTests(unittest.TestCase):
    def test_isolated_and_inherited_stalls(self):
        rows = [(0, 0, 3, 5), (10, 48, 51, 53), (20, 54, 57, 59),
                (30, 60, 63, 65), (40, 66, 69, 71), (50, 72, 75, 77),
                (60, 78, 81, 83), (70, 84, 87, 89), (80, 90, 93, 95),
                (90, 96, 99, 101), (100, 102, 105, 107), (110, 110, 113, 115)]
        spans = [r[2]-r[0] for r in rows]
        result = reconstruct(rows,10**8,spans)
        peak = result['sensitivity']['1']['peak_episode']
        self.assertEqual((peak['first'],peak['last'],peak['peak'],peak['recovery_rows']), (1,8,1,8))
        self.assertEqual((peak['onset_fresh_ns'],peak['trailing_threshold_residuals']), (38,0))
        self.assertEqual(peak['coerced_by_prior_terminal'],6)
        self.assertEqual(result['ranked_tail_fresh_majority'],1)
        self.assertEqual(result['ranked_tail_inherited_majority'],0)

    def test_separates_repeated_and_censored_stalls(self):
        rows = [(0,1,4,5),(10,22,25,26),(20,38,41,43),(30,44,47,49)]
        lag=[1,12,18,14]
        debt=[0,0,6,13]
        runs=episodes(rows,lag,debt,[1,12,12,1],{1,2},10)
        self.assertEqual(len(runs),1)
        self.assertFalse(runs[0]['observed_recovery'])
        self.assertEqual(runs[0]['trailing_threshold_residuals'],1)
        self.assertIsNone(runs[0]['recovery_rows'])

    def test_dispatch_and_gap_context(self):
        rows=[(0,0,3,4),(15000,15000,15002,15004),(17000,17000,17030,17040)]
        got=reconstruct(rows,0,[3,2,30])
        self.assertEqual(got['gap_context']['10000']['gaps'],1)
        self.assertEqual(got['gap_context']['10000']['ranked_tail_preceded_by_gap'],0)
        self.assertEqual(got['p99_ns'],30)
        self.assertEqual(got['dispatch_clusters']['singleton'],1)

    def test_manifest_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'source').write_bytes(b'data')
            manifest=root/'manifest'
            item=sha256(b'data').hexdigest()+'  source\n'
            manifest.write_text(item)
            self.assertEqual(verify_manifest(root,manifest,1), {'source'})
            manifest.write_text(item*2)
            with self.assertRaises(ValueError):
                verify_manifest(root,manifest,2)
            manifest.write_text(item.replace('source','../source'))
            with self.assertRaises(ValueError):
                verify_manifest(root,manifest,1)
            manifest.write_text(item)
            (root/'source').write_bytes(b'changed')
            with self.assertRaises(ValueError):
                verify_manifest(root,manifest,1)


if __name__ == '__main__':
    unittest.main()

