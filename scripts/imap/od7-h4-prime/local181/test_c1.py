"""Primary row and boundary controls for the independent §181 C1 reader."""

import unittest

import c1_replay as native


class C1ReaderTests(unittest.TestCase):
    def setUp(self):
        self.before = {"generations":[100,101,102],"counts":[0,0,0],"clock_ns":0,
                       "free":native.RESERVE}
        self.slots = [{"id":0,"partitions":[21],"use_index":0,"owner":0,"endpoint":0},
                      {"id":1,"partitions":[71],"use_index":0,"owner":1,"endpoint":1}]
        digest = native.prev.VALUE_DIGEST
        self.rows = [(0,21,0,0,0,100,1,0,0,900000,900000,4096,digest),
                     (1,71,0,1,1,101,1,900000,900000,1800000,1800000,4096,digest)]

    @staticmethod
    def pack(rows):
        return b"".join(native.prev.ROW.pack(*row) for row in rows)

    def test_native_rows_pair_with_180_and_reconstruct_clock(self):
        binary = self.pack(self.rows)
        counts, result, clock = native.check_phase(binary,binary,self.slots,self.before)
        self.assertEqual((counts,clock),([1,1,0],1800000))
        self.assertEqual([len(group) for group in result["metrics"]],[2,2,1,1,1,1])

    def test_rejects_duplicate_wrong_generation_times_and_value(self):
        reference = self.pack(self.rows)
        for field, altered, expected in (
            (0,0,"lost, duplicated or rerouted GET"),
            (5,102,"row generation drift"),
            (7,0,"C1 scheduling discontinuity"),
            (12,bytes(32),"SDK outcome or Value differs"),
        ):
            with self.subTest(field=field):
                second = list(self.rows[1])
                second[field] = altered
                with self.assertRaisesRegex(ValueError, expected):
                    native.check_phase(self.pack([self.rows[0],second]),reference,self.slots,self.before)

    def test_both_inter_phase_and_final_boundary_are_checked(self):
        after = dict(self.before,counts=[1,1,0],clock_ns=1800000)
        native.check_edge(self.before,after,self.before,0,[1,1,0],1800000)
        for changed in (dict(self.before,counts=[0,1,0]),dict(self.before,generations=[100,200,102])):
            with self.assertRaisesRegex(ValueError,"inter-phase"):
                native.check_edge(changed,after,self.before,0,[1,1,0],1800000)
        with self.assertRaisesRegex(ValueError,"phase-end reserve"):
            native.check_edge(self.before,dict(after,free=native.RESERVE-1),self.before,0,[1,1,0],1800000)

    def test_nearest_rank_on_c1_populations(self):
        self.assertEqual(native.rank(list(range(1,65537)),99),64881)
        self.assertEqual(native.rank(list(range(1,65537)),9999,10000),65530)


if __name__ == "__main__":
    unittest.main()
