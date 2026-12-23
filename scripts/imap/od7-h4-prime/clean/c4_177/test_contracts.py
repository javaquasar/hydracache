"""Offline contract checks. HC_C4_CONTRACTS_TEST_EXPORT selects a native fixture."""

from copy import deepcopy
from pathlib import Path
import os
import tempfile
import unittest

import contracts as c
from matrix import json_bytes


class C4ContractsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        placement, ports, _ = c.reference_placement(c.REFERENCE)
        cls.expected = c.expected_rows(placement, ports)
        native = os.environ.get("HC_C4_CONTRACTS_TEST_EXPORT")
        cls.native = Path(native) if native else None
        cls.fixture = {name: json_bytes(value) for name, value in cls.expected.items()}
        if cls.native is not None:
            cls.fixture = {name: (cls.native / f"{name}.json").read_bytes() for name in cls.expected}

    def setUp(self):
        work = c.SECTION / "section-177/contract-tests"
        work.mkdir(parents=True, exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=work, prefix="test-contracts-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "export"
        self.folder.mkdir()
        for name, raw in self.fixture.items():
            self.path(name).write_bytes(raw)

    def path(self, name):
        return self.folder / f"{name}.json"

    def mutate(self, name, field_path, replace):
        raw = self.path(name).read_bytes()
        document = c.read_json(raw, name)
        parent = document
        for key in field_path[:-1]:
            parent = parent[key]
        parent[field_path[-1]] = replace
        self.path(name).write_bytes(json_bytes(document))
        return raw

    def test_complete_plan_summary_and_pairing(self):
        summary = c.verify(self.folder)
        self.assertTrue(summary["passed"])
        self.assertTrue(summary["local_plan_only"])
        self.assertFalse(summary["stand_authorized"])
        self.assertFalse(summary["runtime_placement_verified"])
        self.assertFalse(summary["qualification"])
        self.assertEqual((summary["position_count"], summary["phase_count"], len(summary["pairs"])), (12, 160, 6))
        self.assertEqual([row["attempt_id"] for row in summary["rows"]], [row.attempt_id for row in c.roster()])
        self.assertEqual([pair["phase_count"] for pair in summary["pairs"]], [8, 8, 16, 16, 16, 16])
        self.assertTrue(all(pair["matched"] and "-c4-b-" in pair["b_attempt"] and "-c4-e-" in pair["e_attempt"]
                            for pair in summary["pairs"]))
        self.assertEqual(summary["placement_plan"]["leader_slot"], 2)
        self.assertEqual(len(summary["placement_plan"]["primary"]), 271)

    def test_truncation_duplicate_json_and_foreign_row(self):
        name = "cal-c4-b-128-1"
        path = self.path(name)
        good = path.read_bytes()
        path.unlink()
        self.assertRejected("inventory")
        path.write_bytes(good[:-10])
        self.assertRejected("invalid JSON")
        path.write_bytes(b'{"policy":"E",' + good[1:])
        self.assertRejected("duplicate JSON member")
        path.write_bytes(self.fixture["cal-c4-e-128-1"])
        self.assertRejected("\\.position")
        path.write_bytes(good)
        self.path("foreign").write_bytes(good)
        self.assertRejected("unexpected")

    def test_truncated_duplicated_and_reordered_phases(self):
        name = "full-c4-b-128-1"
        entries = self.expected[name]["contracts"]
        for invalid, reason in (
            (entries[:-1], "expected 16 items"),
            ([entries[0], entries[0], *entries[2:]], "\\.name"),
            ([entries[2], entries[1], entries[0], *entries[3:]], "\\.name"),
            (list(reversed(entries)), "\\.name"),
        ):
            with self.subTest(reason=reason):
                raw = self.mutate(name, ("contracts",), invalid)
                self.assertRejected(reason)
                self.path(name).write_bytes(raw)

    def test_flags_sizes_stages_and_dispatch_substitutions(self):
        name = "full-c4-b-128-1"
        dispatch = ("contracts", 0, "block", "dispatch")
        for key, bad in (
            (("policy",), "E"), (("payload_bytes",), 4096), (("local_plan_only",), False),
            (("stand_authorized",), True), (("qualification",), 0), (("map_sha256",), "a" * 64),
            (("warmup",), "0" * 64), (("measurement",), "0" * 64),
            (dispatch + ("observation_sensors",), "on"), (dispatch + ("sdk_request_stages_observed",), True),
            (dispatch + ("server_request_events_observed",), True), (dispatch + ("arm", "marked"), True),
            (dispatch + ("arm", "generator"), "c1"), (dispatch + ("load_source",), "paced"),
            (dispatch + ("mode",), "paced"), (dispatch + ("limit",), 5), (dispatch + ("rate",), 1745),
            (dispatch + ("grid_cpus",), ["0", "1", "2"]), (dispatch + ("pacer_cpu",), 5),
            (dispatch + ("namespace_isolated",), False), (dispatch + ("stage",), "calibration"),
            (dispatch + ("payload_bytes",), 4096),
        ):
            with self.subTest(field=key):
                raw = self.mutate(name, key, bad)
                self.assertRejected(str(key[-1]))
                self.path(name).write_bytes(raw)

    def test_phase_contract_digests_and_owner_data_are_verified(self):
        name = "full-c4-e-4096-2"
        original = self.expected[name]["contracts"][15]["contract"]
        for field in ("schedule_sha256", "ordered_keys_sha256", "ordered_endpoints_sha256",
                      "k_histogram_by_endpoint", "terminal_ids_by_endpoint"):
            substitute = deepcopy(original[field])
            if isinstance(substitute, str):
                substitute = "0" * 64
            else:
                substitute.reverse()
            with self.subTest(field=field):
                raw = self.mutate(name, ("contracts", 15, "contract", field), substitute)
                self.assertRejected(field)
                self.path(name).write_bytes(raw)

    def test_agreeing_b_and_e_can_still_substitute_the_stock_schedule(self):
        names = ("full-c4-b-4096-2", "full-c4-e-4096-2")
        for name in names:
            self.mutate(name, ("contracts", 0, "contract", "schedule_sha256"), "0" * 64)
        self.assertRejected("schedule_sha256")

    def test_rejects_an_unpinned_reference_even_with_complete_export(self):
        reference = self.root / "other.tar.gz"
        reference.write_bytes(b"not the sealed archive")
        with self.assertRaisesRegex(ValueError, "placement archive SHA-256 differs"):
            c.verify(self.folder, reference=reference)

    def assertRejected(self, reason):
        with self.assertRaisesRegex(ValueError, reason):
            c.load_export(self.folder, self.expected)


if __name__ == "__main__":
    unittest.main()
