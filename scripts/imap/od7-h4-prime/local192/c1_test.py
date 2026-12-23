from pathlib import Path
import tempfile
import unittest

import c1_timeline as reader


class TimelineTests(unittest.TestCase):
    def test_nearest_rank_and_boundary(self):
        self.assertEqual(reader.p99(list(range(1,101))),99)
        self.assertEqual(reader.p99([7,3]),7)
        source = [
            (0,1,1,1,0,0), (0,2,1,1,1,1), (0,3,1,1,2,2),
            (29*reader.NSEC,4,1,1,0,3),(29*reader.NSEC,5,1,1,1,4),(29*reader.NSEC,6,1,1,2,5)]
        result=reader.analyze_bins(source,30*reader.NSEC,2,False)
        self.assertEqual([x["count"] for x in result["bins"][0]],[2,2,2])

    def test_circular_shifts_exact(self):
        values = [[0,0,0],[1,1,1],[9,9,9],[3,3,3],[2,2,2]]
        result = reader.coincidence(values, 2)
        self.assertEqual(result["observed"],1)
        self.assertEqual(result["histogram"],{0:24,1:1})
        values[2][0], values[4][0] = values[4][0], values[2][0]
        self.assertEqual(reader.coincidence(values, 2)["observed"], 0)

    def test_convolution(self):
        values = [[0,0,0],[1,1,1],[9,9,9],[3,3,3],[2,2,2]]
        one = reader.coincidence(values, 2)
        result = reader.pooled([one,one])
        self.assertEqual(result["observed"],2)
        self.assertAlmostEqual(result["p_shift"],1/625)

    def test_manifest_integrity(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            raw = folder/"raw"
            raw.mkdir()
            source = raw/"phase.json"
            source.write_bytes(b"{}")
            check = folder/"sum.txt"
            line = f"{reader.sha(source)}  ./phase.json\n"
            check.write_text(line)
            self.assertEqual(reader.manifest(raw,check),1)
            check.write_text(line+line)
            with self.assertRaisesRegex(ValueError,"manifest path"):
                reader.manifest(raw,check)
            check.write_text(line)
            source.write_bytes(b"[]")
            with self.assertRaisesRegex(ValueError,"file SHA"):
                reader.manifest(raw,check)

    def test_closed_order_and_owner(self):
        def attempt(i, base):
            return dict(id=i,owner_slot=i,endpoint_slot=i,issue=None,scheduled_ns=base,done_ns=base+3,
                        primary=dict(start_ns=base+1,reply_ns=base+2,issue=None))
        ledger = dict(first_failure_id=None,peak_active=1,elapsed_ns=32*reader.NSEC+3,
                      planned=100000,attempts=[attempt(0,2*reader.NSEC),attempt(1,32*reader.NSEC)])
        phase = dict(measurement=dict(ledger=ledger))
        plan = dict(slots=[dict(id=i,owner=i,endpoint=i) for i in range(2)])
        self.assertEqual(len(reader.collect(phase,plan)[0]),1)
        ledger["attempts"][1]["scheduled_ns"] = 2*reader.NSEC+1
        with self.assertRaisesRegex(ValueError,"ordering"):
            reader.collect(phase,plan)
        ledger["attempts"][1]["scheduled_ns"] = 32*reader.NSEC
        plan["slots"][1]["owner"] = 2
        with self.assertRaisesRegex(ValueError,"owner/plan"):
            reader.collect(phase,plan)


if __name__ == "__main__":
    unittest.main()

