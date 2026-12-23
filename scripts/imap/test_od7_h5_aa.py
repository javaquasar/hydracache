import contextlib
from copy import deepcopy
from hashlib import sha256
import io
from pathlib import Path
import unittest
from unittest.mock import patch

import od7_h5_aa as aa


def get(id_, *, block=0, endpoint=0, start=10, reply=20, scheduled=0):
    return aa.Get(block, id_, endpoint, 10 + id_, scheduled, start, reply)


class FrozenInputTests(unittest.TestCase):
    def test_digest_and_size_reject_replacement(self):
        path = Path("block-000.json")
        original = b'{"value":100}'
        digest = sha256(original).hexdigest()
        with patch.object(Path, "read_bytes", return_value=original):
            self.assertEqual(aa.verified_json(path, digest, len(original)), {"value": 100})
            with self.assertRaisesRegex(ValueError, "SHA-256 or size mismatch"):
                aa.verified_json(path, digest, len(original) + 1)
        with patch.object(Path, "read_bytes", return_value=b'{"value":101}'):
            with self.assertRaisesRegex(ValueError, "SHA-256 or size mismatch"):
                aa.verified_json(path, digest, len(original))

    def test_cli_fails_before_writing_on_replaced_scope(self):
        stderr = io.StringIO()
        with patch.object(Path, "read_bytes", return_value=b"{}"), patch.object(Path, "mkdir") as mkdir:
            with contextlib.redirect_stderr(stderr):
                result = aa.main(["--scope", "scope.json", "--output-dir", "results"])
            mkdir.assert_not_called()
        self.assertEqual(result, 2)
        self.assertIn("SHA-256 or size mismatch", stderr.getvalue())

    def test_existing_either_output_is_left_untouched(self):
        for filename in aa.OUTPUTS:
            stderr = io.StringIO()
            with self.subTest(filename=filename), contextlib.redirect_stderr(stderr):
                with patch.object(Path, "exists", lambda path: path.name == filename):
                    with patch.object(aa, "replay") as replay, patch.object(Path, "open") as open_file:
                        self.assertEqual(aa.main(["--output-dir", "retained"]), 2)
                    replay.assert_not_called()
                    open_file.assert_not_called()
                self.assertIn(f"output already exists: {Path('retained') / filename}", stderr.getvalue())


class BlockValidationTests(unittest.TestCase):
    def setUp(self):
        self.routes = [(0, 7), (1, 8)]
        phase = {"planned": 2, "first_failure_id": None, "attempts": []}
        measurement = {"passed": True, "transport": None, "stop_reason": None, "phase": phase}
        self.block = {
            "index": 1, "arm": "B", "generator": "linux", "plan_sha256": "seal",
            "marked": False, "server_marks": None, "passed": True, "issue": None,
            "measurement": measurement,
        }
        for i in (1, 0):
            phase["attempts"].append({
                "id": i, "endpoint_slot": i, "owner_slot": i, "issue": None, "restore": None,
                "primary": {"issue": None, "start_ns": 10 - i, "reply_ns": 20 - i},
                "scheduled_ns": 0, "done_ns": 30,
            })

    def parse(self, block):
        return aa.parse_block(block, 1, "linux", "B", "seal", self.routes)

    def test_out_of_order_rows_are_joined_by_id(self):
        rows = self.parse(self.block)
        self.assertEqual([(r.id, r.slot, r.partition, r.start) for r in rows], [(0, 0, 7, 10), (1, 1, 8, 9)])

    def test_rejects_wrong_scope_and_missing_rows(self):
        for field, value in (("marked", True), ("arm", "A"), ("index", 5), ("plan_sha256", "replacement")):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "wrong block identity"):
                self.parse(self.block | {field: value})
        self.block["measurement"]["phase"]["attempts"].pop()
        with self.assertRaisesRegex(ValueError, "incomplete GET phase"):
            self.parse(self.block)

    def test_rejects_duplicate_rerouted_and_bad_clock_rows(self):
        phase = self.block["measurement"]["phase"]
        rows = phase["attempts"]
        original = deepcopy(rows[0])
        for replacement, message in (
            (original | {"id": 0}, "route or outcome differs"),
            (original | {"endpoint_slot": 0}, "route or outcome differs"),
            (original | {"done_ns": 18}, "invalid client chronology"),
        ):
            with self.subTest(replacement=replacement), self.assertRaisesRegex(ValueError, message):
                rows[0] = replacement
                self.parse(self.block)
        rows[0] = original
        rows[1] = original
        with self.assertRaisesRegex(ValueError, "invalid or duplicate ID"):
            self.parse(self.block)


class ProximityTests(unittest.TestCase):
    def test_first_and_last_use_actual_time_and_open_left_closed_right(self):
        target = get(9, start=100, reply=500_000)
        starts = aa.Starts([
            target, get(10, start=100), get(8, start=299_999), get(1, start=500_000),
            get(0, start=500_001), get(4, endpoint=1, start=400_000), get(3, endpoint=2, start=500_001),
        ])
        self.assertEqual(starts.next(target), ((299_999, 8), False))
        self.assertEqual(starts.distances(target, 0), ("has_later_by_reply", 200_001, 0))
        stats = aa.proximity([target], [starts])["relations"]
        self.assertEqual(stats["same"]["first"], [0, 0, 1])
        self.assertEqual(stats["same"]["last"], [1, 1, 1])
        self.assertEqual(stats["other_plus_1"]["first"], [1, 1, 1])
        self.assertEqual(stats["other_plus_2"]["first_after_reply"], 1)

    def test_no_later_start_and_cross_block_rejected(self):
        row = get(0)
        starts = aa.Starts([row, get(1, endpoint=1, start=row.start)])
        self.assertEqual(starts.distances(row, 0), ("no_later_in_block", None, None))
        self.assertEqual(starts.distances(row, 1), ("no_later_in_block", None, None))
        with self.assertRaisesRegex(ValueError, "one block"):
            aa.Starts([row, get(1, block=1)])
        with self.assertRaisesRegex(ValueError, "different blocks"):
            starts.distances(get(0, block=1), 0)

    def test_rank_keeps_tied_rows_by_identity(self):
        rows = [get(i, reply=100) for i in range(100)]
        detail, tail = aa.rank_detail(rows[::-1], aa.CLOCKS[1])
        self.assertEqual((detail["rank"], detail["pivot"], detail["strictly_above_pivot_value"]), (99, [0, 98, 0], 0))
        self.assertEqual([r.id for r in tail], [99])


class PlanStructureTests(unittest.TestCase):
    def test_exact_cycle_and_plan_distances_are_independent_of_sdk_time(self):
        rows = [aa.Get(0, i, (0, 1, 0)[i % 3], i % 3, 0, 20 - i, 20) for i in range(8)]
        cycle, gaps = aa.planned_structure(rows[::-1], period=3)
        self.assertEqual((cycle["compared_ids"], cycle["matching_ids"], cycle["complete_cycles"]), (5, 5, 2))
        self.assertTrue(cycle["exact_repetition"])
        self.assertTrue(cycle["first_cycle_complete"])
        self.assertEqual(cycle["complete_cycles_with_all_partitions"], 2)
        self.assertEqual(gaps, [2, 3, 1, 2, 3, 1, None, None])
        self.assertEqual(aa.planned_gap_counts([rows[5], rows[6], rows[7]], gaps), [
            {"n": 2, "no_next_id": 1, "by_id_gap": {1: 1}}, {"n": 1, "no_next_id": 1, "by_id_gap": {}},
            {"n": 0, "no_next_id": 0, "by_id_gap": {}},
        ])

    def test_distinguishes_incomplete_cycle_and_non_repetition(self):
        rows = [aa.Get(0, i, 0, p, 0, 0, 0) for i, p in enumerate([0, 1, 1, 0, 1, 2])]
        cycle, _ = aa.planned_structure(rows, period=3)
        self.assertEqual(cycle["matching_ids"], 2)
        self.assertFalse(cycle["exact_repetition"])
        self.assertFalse(cycle["first_cycle_complete"])
        self.assertEqual(cycle["complete_cycles_with_all_partitions"], 1)
        with self.assertRaisesRegex(ValueError, "one complete block"):
            aa.planned_structure(rows[:-1] + [get(5, block=1)], period=3)

    def test_groups_partition_and_signed_actual_offsets_by_arm(self):
        examples = [
            {"id": 1, "partition": 0, "side": "A_only", "slow_next_id": 3, "fast_next_id": 2},
            {"id": 4, "partition": 0, "side": "B_only", "slow_next_id": 5, "fast_next_id": 6},
            {"id": 2, "partition": 1, "side": "B_only", "slow_next_id": 1, "fast_next_id": 3},
        ]
        self.assertEqual(aa.discordant_partition_gaps(examples, [1, 1, 1, 1, 1]), [
            {"partition": 0, "actual_next_id_gap_A": 2, "actual_next_id_gap_B": 1,
             "planned_next_same_owner_id_gap": 1, "count": 2},
            {"partition": 1, "actual_next_id_gap_A": 1, "actual_next_id_gap_B": -1,
             "planned_next_same_owner_id_gap": 1, "count": 1},
        ])


class PairedTests(unittest.TestCase):
    def test_xor_pairing_uses_opposite_blocks_and_rejects_mismatched_route(self):
        blocks = [[get(3, block=i)] for i in range(8)]
        pairs = aa.adjacent_pairs(blocks, "BAABABBA", None)
        self.assertEqual([(a.block, b.block) for a, b in pairs], [(1, 0), (2, 3), (4, 5), (7, 6)])
        blocks[0][0] = get(3, block=0, endpoint=1)
        with self.assertRaisesRegex(ValueError, "disagree on ID or route"):
            aa.adjacent_pairs(blocks, "BAABABBA", None)
        with self.assertRaisesRegex(ValueError, "opposite arms"):
            aa.adjacent_pairs(blocks, "AABBABBA", None)

    def test_next_pattern_requires_same_id_both_gaps_and_unambiguous_time(self):
        start = 10
        next_time = start + aa.CUT + 1
        slow = get(0, start=start, reply=next_time + aa.NEAR[0])
        fast = get(0, block=1, start=start, reply=next_time - 1)
        slow_starts = aa.Starts([slow, get(1, start=next_time)])
        for successor, stamp, tied, matches in (
            (1, next_time, False, True),
            (2, next_time, False, False),
            (1, next_time - 1, False, False),
            (1, next_time, True, False),
        ):
            with self.subTest(successor=successor, stamp=stamp, tied=tied):
                rows = [fast, get(successor, block=1, start=stamp)]
                if tied:
                    rows.append(get(3, block=1, start=stamp))
                timing = aa.next_start_metrics(slow, fast, [slow_starts, aa.Starts(rows)])
                self.assertEqual(timing["tied_next"], tied)
                self.assertEqual(timing["strict_pattern"], matches)
        self.assertEqual(aa.next_start_metrics(slow, fast, [slow_starts, aa.Starts([fast])]),
                         {"missing_next": True})


if __name__ == "__main__":
    unittest.main()
