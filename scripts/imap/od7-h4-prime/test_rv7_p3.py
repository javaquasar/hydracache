"""Arithmetic controls and optional read-only verification against the real V3 archive."""
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

import rv7_p3 as p


def position(n, latency=1000):
    plan = dict(run_id=f"{n:032x}", registration_sha256=f"{n:064x}",
                member_binary_sha256="b" * 64, measurement_binary_sha256="c" * 64)
    return p.registration(plan, n), {
        k: dict(rank=9900, p99_ns=latency, successful=10000, terminal=10000,
                completed_in_release_window=9997, completed_in_drain=3) for k in p.LOADS}


class PairTests(unittest.TestCase):
    def test_scout_requires_prior_live_s_and_exact_plans_without_launch(self):
        import rv7_v3 as v3
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as work:
            base = Path(work)
            record = dict(scout_position=1, mode="sequential", seed=p.SEED, plans=p.SCOUT_PLANS,
                          samples=dict(inflight_1=10000, util_50=50000, util_80=50000),
                          source_manifest_sha256=p.SOURCE)
            with patch("rv7_p3_space.require_space") as space:
                v3.scout_admission(record, base / "S", base / "S-export")
                space.assert_called_once_with(base, base, 2)
                with self.assertRaises(ValueError):
                    v3.scout_admission(dict(record, plans=p.PLANS), base / "S", base / "S-export")
                with self.assertRaises(ValueError):
                    v3.scout_admission(dict(record, scout_position=2, mode="p3"),
                                       base / "P", base / "P-export")
                (base / "P").mkdir()
                with self.assertRaises(ValueError):
                    v3.scout_admission(record, base / "S", base / "S-export")

    def test_scout_is_separate_and_requires_observed_overlap(self):
        pair = []
        for i in [1, 2]:
            plan, cells = position(i)
            profile = p.registration(plan, i, scout=True)
            self.assertEqual(profile["mode"], ["sequential", "p3"][i-1])
            for label in p.COUNTS:
                cells[label].update(successful=50000, terminal=50000, rank=49500,
                                    completed_in_release_window=49997)
            pair.append((profile, dict(cells=cells, early_starts=dict.fromkeys(p.COUNTS, i-1),
                                       simulated=False)))
        self.assertFalse(p.scout_direction(pair)["release_eligible"])
        for positions in (pair[:1], pair[::-1], pair + pair):
            with self.assertRaises(ValueError):
                p.scout_direction(positions)
        with self.assertRaises(ValueError):
            p.compare_prefix([(profile, result["cells"]) for profile, result in pair])
        with self.assertRaises(ValueError):
            p.registration(plan, 3, scout=True)
        pair[1][1]["early_starts"]["util_80"] = 0
        with self.assertRaises(ValueError):
            p.scout_direction(pair)

    def test_scout_exact_pacer_and_truncation(self):
        from fractions import Fraction
        from rv7_firstread import StreamPhase
        profile = p.registration(position(2)[0], 2, scout=True)
        for label, rate in [("util_50", 1987.4002425789731), ("util_80", 3179.840388126357)]:
            rows = [dict(id=i, scheduled_ns=round(Fraction(i / rate) * 10**9), done_ns=0)
                    for i in range(50000)]
            p.check_offsets(label, rows, profile)
            with self.assertRaises(ValueError):
                p.check_offsets(label, rows[:10000], profile)
            with self.assertRaises(ValueError):
                p.check_offsets(label, rows)
            phase = StreamPhase(label, 1, last=2, count=p.count_for(label, profile))
            for row in rows:
                phase.event(dict(event="issued", phase=label, id=row["id"]), row["id"]+3)
            phase.event(dict(event="closed", phase=label), 50003)
            with self.assertRaises(ValueError):
                phase.event(dict(event="issued", phase=label, id=50000), 50004)

    def test_shared_predecessors_only_count_for_sliding_window(self):
        import rv7_observer as counters
        row = dict.fromkeys(counters.P3_FIELDS, 0)
        row.update(enabled=1, admitted_pairs_total=3, completed_pairs_total=3,
                   started_followers_before_head_ready_total=3)
        row[counters.P3_REASON_FIELD] = dict.fromkeys(counters.P3_REASONS, 0)
        counters._check_p3(row, {}, "p3", 4, 0, sliding=True)
        for size, sliding in [(4, False), (3, True), (0, True)]:
            with self.assertRaises(ValueError):
                counters._check_p3(row, {}, "p3", size, 0, sliding=sliding)

    def test_orders_and_ratio_orientation(self):
        rows = [position(i) for i in range(1, 17)]
        self.assertEqual(p.compare_prefix(rows)["p3_over_sequential"], [])
        rows.extend([position(17), position(18, 700), position(19, 800), position(20)])
        result = p.compare_prefix(rows)
        self.assertFalse(result["release_eligible"])
        self.assertEqual(result["p3_over_sequential"],
                         [dict.fromkeys(p.LOADS, [n, 1000]) for n in (700, 800)])

    def test_gate_each_cell_each_pair(self):
        for i in range(1, 16, 2):
            for label in p.LOADS:
                rows = [position(n) for n in range(1, 19)]
                for value in (950, 1050, 949, 1051):
                    rows[i][1][label]["p99_ns"] = value
                    if 950 <= value <= 1050:
                        p.compare_prefix(rows)
                    else:
                        with self.assertRaisesRegex(ValueError, "A/A"):
                            p.compare_prefix(rows)

    def test_identity_failures(self):
        for key in ("run_id", "registration_sha256", *p.BINARIES, "release_eligible", "mode",
                    "source_manifest_sha256", "rates", "samples", "seed", "position"):
            a, b = position(1), position(2)
            b[0][key] = a[0][key] if key in ("run_id", "registration_sha256") else "0" * 64
            with self.assertRaises(ValueError, msg=key):
                p.compare_prefix([a, b])
        for bad in (0, 21, True):
            with self.assertRaises(ValueError):
                position(bad)

    def test_drain_or_cell_loss(self):
        for key in ("rank", "terminal", "successful", "completed_in_drain", "p99_ns"):
            row = position(1)
            row[1]["util_80"][key] = 0
            with self.assertRaises(ValueError):
                p.compare_prefix([row])
        row = position(1)
        del row[1]["inflight_1"]
        with self.assertRaises(ValueError):
            p.compare_prefix([row])

    def test_offset_rounding_and_tamper(self):
        for label, divisor in p.COUNTS.items():
            rows = [dict(id=i, scheduled_ns=(i * p.DEN + divisor // 2) // divisor, done_ns=0)
                    for i in range(10000)]
            p.check_offsets(label, rows)
            self.assertEqual(rows[divisor // 2]["scheduled_ns"], 1257924774)
            rows[divisor // 2]["scheduled_ns"] -= 1
            with self.assertRaises(ValueError):
                p.check_offsets(label, rows)

    @unittest.skipUnless(os.environ.get("OD7_P3_READBACK"), "optional local V3 readback")
    def test_v3_archive_is_input_only(self):
        base = Path(os.environ["OD7_P3_READBACK"])
        root = base / "export"
        cells = p.archive_inputs(root)
        self.assertEqual([r["p99_ns"] for r in cells.values()], [926293, 1654498, 3751586])
        with (base / "scout/events.jsonl").open("rb") as f:
            events = [row for row in map(json.loads, f)
                      if not row.get("phase", "").startswith("saturation-")]
        self.assertEqual(p.check_stream(root, events), 30000)
        with self.assertRaises(ValueError):
            p.check_stream(root, events[:-1])
        with self.assertRaises(ValueError):
            p.check_stream(root, [dict(r, phase="saturation-1") if r["event"] == "preload_start"
                                  else r for r in events])
        # A projection for checking file handling only. No observation of P3 is inferred.
        grid = p.read(root / "grid.json")
        plan = dict(run_id=grid["registration_id"], registration_sha256=grid["registration_sha256"],
                    member_binary_sha256=grid["build_sha256"],
                    measurement_binary_sha256=(root / "build.txt").read_text().split()[0])
        profile = p.registration(plan, 1)
        with tempfile.TemporaryDirectory() as scratch:
            src, dst = Path(scratch) / "raw", Path(scratch) / "copy"
            shutil.copytree(root, src, ignore=shutil.ignore_patterns("128-saturation*"))
            (src / "comparison.json").write_text(json.dumps(profile))
            shutil.copytree(src, dst)
            replay = p.check_copies(src, dst, profile, events)
            self.assertFalse(replay["stop_authorized"])
            self.assertEqual(replay["cells"], cells)
            with self.assertRaisesRegex(ValueError, "profile mismatch"):
                p.check_copies(src, dst, p.registration(plan, 3), events)
            with self.assertRaisesRegex(ValueError, "copies differ"):
                (dst / "comparison.json").write_text("{}")
                p.check_copies(src, dst, profile, events)


if __name__ == "__main__":
    unittest.main()
