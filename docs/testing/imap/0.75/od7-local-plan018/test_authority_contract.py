"""Executable examples for the PLAN-018 proposal. No production codec or Raft calls."""
from dataclasses import dataclass, replace
import unittest


@dataclass(frozen=True)
class Request:
    kind: str
    generation: int
    term: int
    cut: int
    intent: str
    parent: "Request | None" = None
    receipt: "Receipt | None" = None


@dataclass(frozen=True)
class Receipt:
    """An already authenticated statement in this example, never a proof of origin."""
    parent: Request
    intent: str
    term: int
    cut: int
    destination: str = "B@1"


START = Request("StartV2", 1, 2, 6, "wave-4-A-to-B")
PROOF = Receipt(START, "wave-4-task-0-prefix-1", 2, 8)
MOVE = Request("PromoteV2", 1, 2, 8, PROOF.intent, START, PROOF)


class History:
    """One protected group. Request equality stands in for canonical key equality."""

    def __init__(self):
        self.floor = 0
        self.configuration = 0
        self.index = 0
        self.outcomes = {}
        self.active = None
        self.owner = "A"

    def activate(self, index, *, all_capable, idle):
        if not (all_capable and idle and index > self.index and not self.floor):
            return False
        self.floor = self.index = index
        return True

    def change(self, index):
        # Both enter and leave joint count, even when the final set is identical.
        assert index > self.index
        self.configuration = self.index = index

    def apply(self, i, entry_term, request, *, valid_intent=True):
        assert self.floor and i > self.index
        self.index = i
        if request in self.outcomes:
            return self.outcomes[request]
        result = self._decide(i, entry_term, request, valid_intent)
        self.outcomes[request] = (result, i)
        return result, i

    def _decide(self, i, term, req, valid):
        if req.kind not in ("StartV2", "PromoteV2", "CancelV2"):
            return "unsupported"
        if req.generation != 1 or req.term != term or not (
            max(self.floor, self.configuration) <= req.cut < i
        ):
            return "stale"
        if not valid:
            return "intent"
        if req.kind == "StartV2":
            if self.active or req.parent:
                return "intent"
            self.active = req
            return "started"
        parent = req.parent
        if not parent or parent != self.active or self.outcomes[parent][1] > req.cut:
            return "parent"
        if req.kind == "CancelV2":
            self.active = None
            return "cancelled"
        if parent.term != term or self.configuration > parent.cut:
            return "renew"
        # Only binding is modeled. The task in this fixture always targets B@1.
        if req.receipt != Receipt(parent, req.intent, term, req.cut):
            return "receipt"
        self.owner = "B"
        self.active = None
        return "moved"


class Contract(unittest.TestCase):
    def setUp(self):
        self.h = History()
        self.assertTrue(self.h.activate(4, all_capable=True, idle=True))

    def test_mixed_and_busy_groups_stay_inactive(self):
        for supported, idle in [(False, True), (True, False)]:
            group = History()
            self.assertFalse(group.activate(4, all_capable=supported, idle=idle))
            self.assertEqual(group.floor, 0)

    def test_late_legacy_and_standalone(self):
        for i, kind in enumerate(("Start", "Promote", "Standalone"), 5):
            self.assertEqual(self.h.apply(i, 2, replace(START, kind=kind))[0], "unsupported")
        self.assertEqual(self.h.owner, "A")
        self.assertIsNone(self.h.active)

    def test_same_voters_after_two_changes_and_duplicate_decisions(self):
        self.h.change(7)
        self.h.change(8)
        self.assertEqual(self.h.apply(9, 2, START), ("stale", 9))
        fresh = replace(START, cut=9)
        self.assertEqual(self.h.apply(10, 2, fresh), ("started", 10))
        self.assertEqual(self.h.apply(11, 3, START), ("stale", 9))
        self.assertEqual(self.h.apply(12, 3, fresh), ("started", 10))
        self.assertEqual(len(self.h.outcomes), 2)

    def test_position_and_generation(self):
        for req in (replace(START, cut=3), replace(START, cut=7),
                    replace(START, cut=8), replace(START, generation=2)):
            group = History()
            self.assertTrue(group.activate(4, all_capable=True, idle=True))
            self.assertEqual(group.apply(7, 2, req), ("stale", 7))
        self.assertEqual(self.h.apply(7, 3, START), ("stale", 7))

    def test_intervening_ordinary_positions_and_prior_term_entry(self):
        # Receipt time and current HardState are deliberately absent.
        self.assertEqual(self.h.apply(8, 2, START), ("started", 8))
        self.assertEqual(self.h.apply(10, 2, MOVE), ("moved", 10))
        self.assertEqual(self.h.apply(11, 3, MOVE), ("moved", 10))
        self.assertIsNone(self.h.active)

    def test_missing_or_different_parent(self):
        self.h.apply(7, 2, START)
        for i, parent in enumerate((None, replace(START, cut=5)), 9):
            self.assertEqual(self.h.apply(i, 2, replace(MOVE, parent=parent))[0], "parent")
        self.assertEqual(self.h.owner, "A")

    def test_renew_after_term_or_configuration_change(self):
        for term in (2, 3):
            group = History()
            group.activate(4, all_capable=True, idle=True)
            group.apply(7, 2, START)
            if term == 2:
                group.change(8)
            self.assertEqual(group.apply(9, term, replace(MOVE, term=term)), ("renew", 9))
            self.assertEqual(group.owner, "A")

    def test_authorized_cancellation_and_restart_after_freeze(self):
        self.h.apply(7, 2, START)
        self.h.change(8)
        self.assertEqual(self.h.apply(9, 2, MOVE), ("renew", 9))
        self.assertEqual(self.h.apply(10, 2, replace(START, cut=9)), ("intent", 10))
        cancel = Request("CancelV2", 1, 2, 10, "cancel-wave-4", START)
        self.assertEqual(self.h.apply(11, 2, cancel), ("cancelled", 11))
        new = replace(START, cut=11, intent="wave-6-A-to-B")
        self.assertEqual(self.h.apply(12, 2, new), ("started", 12))
        self.assertEqual(self.h.apply(13, 2, cancel), ("cancelled", 11))
        self.assertEqual(self.h.apply(14, 2, MOVE), ("renew", 9))
        self.assertEqual(self.h.active, new)
        receipt = Receipt(new, "wave-6-task-0-prefix-1", 2, 14)
        fresh = replace(MOVE, parent=new, cut=14, intent=receipt.intent, receipt=receipt)
        self.assertEqual(self.h.apply(15, 2, fresh), ("moved", 15))
        self.assertEqual(self.h.owner, "B")

    def test_receipt_binding_on_first_application_and_ordered_replay(self):
        for receipt in (None, replace(PROOF, destination="B@2"),
                        replace(PROOF, intent="wave-4-task-0-prefix-2"),
                        replace(PROOF, parent=replace(START, cut=5)),
                        replace(PROOF, term=1), replace(PROOF, cut=7)):
            foreign = replace(MOVE, receipt=receipt)
            entries = [(7, 2, START), (9, 2, foreign), (10, 2, MOVE), (11, 2, foreign)]
            self.assertNotEqual(foreign, MOVE)
            for _ in range(2):
                state = History()
                state.activate(4, all_capable=True, idle=True)
                self.assertEqual(state.apply(*entries[0]), ("started", 7))
                self.assertEqual(state.apply(*entries[1]), ("receipt", 9))
                self.assertEqual(state.owner, "A")
                self.assertEqual(state.apply(*entries[2]), ("moved", 10))
                self.assertEqual(state.apply(*entries[3]), ("receipt", 9))
                self.assertEqual(state.owner, "B")

    def test_invalid_cut_or_prefix_cannot_apply(self):
        self.h.apply(7, 2, START)
        self.assertEqual(self.h.apply(8, 2, MOVE)[0], "stale")
        self.assertEqual(self.h.apply(9, 2, replace(MOVE, cut=6))[0], "parent")
        self.assertEqual(self.h.apply(10, 2, replace(MOVE, cut=9), valid_intent=False)[0], "intent")
        self.assertEqual(self.h.owner, "A")


if __name__ == "__main__":
    unittest.main()
