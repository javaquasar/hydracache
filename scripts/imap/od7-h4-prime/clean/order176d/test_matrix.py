"""Positive and negative controls for the local matrix, independent of Linux execution."""
from copy import deepcopy
from pathlib import Path
import unittest

import matrix as m


BASE = Path("target/od7-pipeline-075/section-176c")


class Matrix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = m.catalog(BASE / "rust01/export")
        cls.ref = m.read(BASE / "trial-01/registration/aa-1-original/reference.json")
        cls.pos = cls.rows["aa-1-original"]
        cls.plan = dict(entries=[dict(case=n, group=g, position=p, ordinal=i, issued=False)
                                for i, (g, n, p) in enumerate(m.cases(cls.rows), 1)], **m.SCOPE)
        cls.pin = m.digest(cls.plan)

    def test_application_totals(self):
        rows = list(self.rows.values())
        self.assertEqual([4] * 2 + [8] * 12, [len(p["blocks"]) for p in rows])
        for key, value in (("measured", 1187840), ("warmup", 100472)):
            self.assertEqual(sum(p[key] * len(p["blocks"]) for p in rows), value)

    def test_semantics_when_input_is_resealed(self):
        b = self.ref["build"]
        m.check_reference(self.ref, self.pos, b)
        for key, mutate in (
                ("plan value", lambda r: r["plans"]["block-007-measurement"].update(schedule_sha256="0" * 64)),
                ("plan missing", lambda r: r["plans"].pop("block-003-warmup")),
                ("grid", lambda r: r["cpu"]["grid"].reverse()),
                ("member", lambda r: r["cpu"]["members"].__setitem__(1, "7")),
                ("member map", lambda r: r["owners"].reverse()),
                ("ports", lambda r: r["roster"]["ports"].reverse()),
                ("mask", lambda r: r["cpu"].update(harness="1-7")),
                ("binding", lambda r: r["order176b"]["position"].update(traversal=2)),
                ("server", lambda r: r["build"].update(daemon_sha256="0" * 64)),
                ("workload", lambda r: r["blocks"][0].update(count=999)),
                ("wrong type", lambda r: r.update(leader_slot=2.0))):
            changed = deepcopy(self.ref)
            mutate(changed)
            with self.subTest(key=key), self.assertRaises(ValueError):
                m.check_reference(changed, self.pos, b)

    def test_local_only(self):
        progress = m.Progress(self.plan, self.pin)
        for row in progress.rows:
            progress.advance(row, self.pin, True, "1" * 64)
        done = progress.complete()
        self.assertEqual(len(done["transitions"]), 14)
        self.assertFalse(any(done[n] for n in ("issued", "execution_authorized", "qualification")))
        self.assertTrue(all(not r["issued"] for r in done["transitions"]))
        with self.assertRaises(ValueError):
            progress.advance(progress.rows[-1], self.pin, True, "1" * 64)

    def test_skip_reuse_wrong_gate_and_stop_at_every_position(self):
        for stop in range(14):
            chain = m.Progress(self.plan, self.pin)
            for row in chain.rows[:stop]:
                chain.advance(row, self.pin, True, "1" * 64)
            current = chain.rows[stop]
            with self.subTest(index=stop):
                for invalid in [chain.rows[(stop + 1) % 14], chain.rows[stop - 1], current | {"issued": True}]:
                    with self.assertRaises(ValueError):
                        chain.advance(invalid, self.pin, True, "1" * 64)
                with self.assertRaisesRegex(ValueError, "foreign ledger"):
                    chain.advance(current, "9" * 64, True, "1" * 64)
                with self.assertRaisesRegex(ValueError, "incomplete"):
                    chain.complete()
                chain.advance(current, self.pin, False, "1" * 64)
                with self.assertRaisesRegex(ValueError, "closed local"):
                    chain.advance(chain.rows[(stop + 1) % 14], self.pin, True, "1" * 64)
                with self.assertRaisesRegex(ValueError, "incomplete"):
                    chain.complete()

    def test_space_boundaries(self):
        for p in self.rows.values():
            expected = 29605888 if p["phase"] == "calibration" else 444596224
            self.assertEqual(m.boundaries(p, 0)["evidence"], expected)
            for i in range(len(p["blocks"])):
                lim = m.boundaries(p, i)
                m.space(lim, lim)
                for key in ("preflight", "scratch", "evidence"):
                    with self.subTest(case=p["position"], block=i, where=key), self.assertRaises(ValueError):
                        m.space(lim, lim | {key: lim[key] - 1})


if __name__ == "__main__":
    unittest.main(verbosity=2)
