"""Negative controls for the single, pre-load H4′ continuation."""
import unittest
from copy import deepcopy
from unittest.mock import patch

import aa_campaign as aa
import continuation as step


def historical():
    rows = []
    for i, name in enumerate(step.EXPECTED):
        variant, generator, _ = name.split("-")
        item = dict(attempt_id="observation-"+name, quickack_variant=variant.upper(), arm_a=dict(generator=generator),
                    slot=i, reference_sha256="ref", map_sha256=step.c.MAP, order="ABBABAAB" if i < 3 else "BAABABBA")
        rows.append(dict(index=i, order=["P", "I"] if i < 3 else ["I", "P"],
                         P=dict(item, profile="plain", scope="paired-01-p", build_receipt_sha256="plain"),
                         I=dict(item, profile="instrumented", scope="paired-01-i", build_receipt_sha256="wire")))
    return dict(scope=step.OLD, rows=rows)


class Continuity(unittest.TestCase):
    def setUp(self):
        plan = self.plan = historical()
        spec = plan["rows"][1]["P"]
        execution = dict(attempt=spec, scope=spec["scope"], host_qdisc_unchanged=True, placement_before=True,
                         placement_after=False, status="failed", exit_code=101)
        reference = dict(leader_slot=2, owners=list(range(271)), map_sha256=step.c.MAP)
        verdict = dict(reference_sha256="ref", passed=False, error="leader", attempted_blocks=0,
                       planned_blocks=8, map_sha256=step.c.MAP)
        owners = dict(reference_sha256="ref", passed=False, error="leader", boundary="initial", map_sha256="other",
                      observation={"Ok":dict(leader_slot=0, owners=list(range(271)))})
        self.args = (execution, spec, verdict, owners, reference)

    def test_only_the_three_independent_positions_are_selected(self):
        engine = step.joint(self.plan)
        builds = dict(build_receipt_sha256="wire", plain_build_receipt_sha256="plain")
        allowed = {("B", "linux"), ("E", "linux")}
        both, rows = engine.pair_roster("paired-02", builds, allowed)
        self.assertEqual([x["order"] for x in rows], [["P","I"], ["I","P"], ["I","P"]])
        for label in "PI":
            self.assertEqual([x["attempt_id"] for x in both[label]],
                             ["observation-e-linux-1", "observation-e-linux-2", "observation-b-linux-2"])
        for bad in (set(), step.SELECTION, {("B", "linux")}):
            with self.assertRaises(ValueError):
                engine.pair_roster("paired-02", builds, bad)
        with self.assertRaises(ValueError):
            engine.pair_roster("paired-02", dict(builds, build_receipt_sha256="changed"), allowed)

    def test_reject_reorder_or_replacement(self):
        for i in (0, 1, 4):
            with patch.object(step, "ORIGINAL", (i, 3, 5)), self.assertRaises(ValueError):
                step.project(self.plan, "P")
        self.plan["rows"][3]["order"].reverse()
        with self.assertRaises(ValueError):
            step.project(self.plan, "I")

    def test_same_reference_schedule_arm_and_binary(self):
        for label in "PI":
            new = step.project(self.plan, label)[2]
            old = self.plan["rows"][5][label]
            step.same_input(old, new, 2, label)
            for key in new:
                with self.subTest(field=key), self.assertRaises(ValueError):
                    step.same_input(old, dict(new, **{key:None}), 2, label)

    def test_different_journal_session_or_false_string(self):
        pin = "f2d8675c49968de6ac556898637a71f1c890f3476f3065397e4f1f533d1d8169"
        with patch.object(step.c, "file_sha", return_value=pin):
            for session, removed in (("elsewhere", True), ("expected", "false"), ("expected", False)):
                with patch.object(step.c, "read", return_value=dict(session=session, journal_removed=removed)):
                    with self.assertRaises(ValueError):
                        step.validate_disposal(step.HERE, dict(session="expected"))
        with patch.object(step.c, "file_sha", side_effect=[pin, "different"]), self.assertRaises(ValueError):
            step.validate_disposal(step.HERE, dict(session="expected"))

    def test_preload_only(self):
        step.validate_stop(*self.args)
        for pos, field, value in ((0,"exit_code",0), (0,"placement_after",True), (2,"attempted_blocks",1),
                                  (2,"passed",True), (3,"boundary","post"), (4,"leader_slot",0),
                                  (4,"owners",list(range(270))), (3,"map_sha256",step.c.MAP)):
            args = deepcopy(self.args)
            args[pos][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                step.validate_stop(*args)

    def test_aa_requires_two_valid_dispositions_including_predecessor(self):
        rows = [dict(id=f"observation-{p.lower()}-{g}-{n}", policy=p, mode=g, gate=dict(passed=True, stops=[]),
                     analysis_sha256="x") for p,g in step.SELECTION for n in (1, 2)]
        fresh = {("B","linux"):[dict(status="observed"),dict(status="observed")],
                 ("C","c1"):[dict(status="technical_stop"),dict(status="unissued")],
                 ("E","linux"):[dict(status="pair_stop"),dict(status="unissued")]}
        with patch.object(aa, "CELLS", sorted(step.SELECTION)):
            decisions = aa.cell_decisions(dict(rows=rows), fresh, None)
            self.assertEqual([x["policy"] for x in decisions if x["admitted"]], ["B"])
            fresh["B","linux"].pop()
            self.assertFalse(any(x["admitted"] for x in aa.cell_decisions(dict(rows=rows), fresh, None)))


if __name__ == "__main__":
    unittest.main()
