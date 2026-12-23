import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import observations213 as observations
from test_read_grid import seed_grid, seed_phase


class ObservationExportTest(unittest.TestCase):
    def test_relative_ladder_shares_one_possible_origin(self):
        first = dict(started_mono_ns=1005, drained_mono_ns=1012,
                     ladder_elapsed_start_ns=4, ladder_elapsed_end_ns=12)
        second = dict(started_mono_ns=1021, drained_mono_ns=1041,
                      ladder_elapsed_start_ns=20, ladder_elapsed_end_ns=40)
        self.assertEqual(observations._origin_bounds([first, second]), [1001, 1001])
        second["ladder_elapsed_end_ns"] -= 1
        self.assertIsNone(observations._origin_bounds([first, second]))
        self.assertIsNone(observations._origin_bounds([]))

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="od7-213-", dir=Path(__file__).parent)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.identities = seed_grid(self.root)
        self.registration = self.identities[0]["registration_sha256"]

    def fixture(self, path):
        return json.loads((self.root / path).read_bytes())

    def update(self, path, **changes):
        data = self.fixture(path)
        data.update(changes)
        (self.root / path).write_text(json.dumps(data), encoding="utf-8")

    def test_registered_preflight_has_individual_worker_finishes(self):
        seed_phase(self.root, self.identities, 0, "idle")
        command = dict(self.fixture("commands/0.json"), registration_sha256=self.registration)
        receipts = [self.fixture(f"results/0-{slot}.json") for slot in range(3)]
        for slot, receipt in enumerate(receipts):
            receipt["finish_ns"] += slot
        preflight = dict(command=command, ready=self.identities, receipts=receipts,
                         published_before_ns=self.fixture("index-0.json")["published_ns"])
        replay = observations.inspect_standalone_preflight(preflight, self.registration)
        self.assertEqual(list(range(6)), replay["confirmed_ids"])
        self.assertEqual({str(i): row["finish_ns"] for i, row in enumerate(receipts)}, replay["finishes_ns"])
        command["registration_sha256"] = "ee" * 32
        with self.assertRaisesRegex(ValueError, "foreign command registration"):
            observations.inspect_standalone_preflight(preflight, self.registration)

    def test_historical_interruption_keeps_confirmed_probe_ids(self):
        for sequence in range(5):
            seed_phase(self.root, self.identities, sequence, "idle" if sequence < 3 else "write-on")
        seed_phase(self.root, self.identities, 5, "write-on", stopped=True)
        result = observations.inspect_observations(self.root)
        self.assertEqual("stopped", result["status"])
        self.assertFalse(result["release_eligible"])
        self.assertFalse(result["publishable"])
        self.assertEqual({"idle"}, set(result["r9"]["windows"]))
        self.assertEqual(list(range(42)), result["r9"]["interruption"]["confirmed_ids"])
        self.assertEqual(10002, result["r9"]["windows"]["idle"]["n"])
        self.assertIn("r9_historical_unregistered_commands", {row["code"] for row in result["stops"]})
        self.assertIn("connection_generation_unobserved", {row["code"] for row in result["stops"]})
        self.assertNotIn("node_id", result["grid"]["members"][0])

    def test_rejects_mixed_command_schemas_and_preserves_a_valid_stage(self):
        for sequence in range(2):
            seed_phase(self.root, self.identities, sequence, "idle")
        self.update("commands/0.json", registration_sha256=self.registration)
        result = observations.inspect_observations(self.root)
        self.assertTrue(result["r9"]["registered_commands"])
        self.assertEqual({"0"}, set(result["r9"]["stages"]))
        self.assertEqual("r9_invalid", result["reason"])

    def test_foreign_pin_and_file_replacement_fail_closed(self):
        result = observations.inspect_observations(self.root, registration_sha256="ee" * 32)
        self.assertIsNone(result["grid"])
        self.assertEqual("grid_identity_invalid", result["reason"])

        validate = observations.grid.grid_identity

        def mutate(root):
            checked = validate(root)
            self.update("grid.json", unused_mutation=True)
            return checked

        with patch.object(observations.grid, "grid_identity", side_effect=mutate):
            result = observations.inspect_observations(self.root)
        self.assertIsNone(result["grid"])
        self.assertEqual({}, result["files"])
        self.assertIn("process_receipts_changed", {row["code"] for row in result["stops"]})

    def test_controller_order_includes_both_drains_and_excludes_paced_off(self):
        source = {
            "r9": {
                "windows": {"idle": {"run": 3}, "write-on": {"run": 6}},
                "stages": {"0": {"published_ns": 10}, "2": {"finishes_ns": {"0": 20}},
                           "3": {"published_ns": 30}, "5": {"finishes_ns": {"0": 40}}},
            },
            "background": {"write-on": {"start_ns": 34, "drain_ns": 50}},
            "boundaries": {},
            "cells": {"128-inflight_1": {"get": {"clock_start_ns": 50}, "drain_ns": 60}},
            "ladders": {"128": {"started_ns": 1, "ended_ns": 2},
                        "4096": {"started_ns": 2, "ended_ns": 3},
                        "write-128": {"started_ns": 3, "ended_ns": 4}},
        }
        self.assertTrue(observations._order_is_212(source))
        source["ladders"]["4096"] = {"started_ns": 60, "ended_ns": 63}
        self.assertFalse(observations._order_is_212(source))
        source["ladders"]["4096"] = {"started_ns": 2, "ended_ns": 3}
        source["background"]["write-on"]["drain_ns"] = 51
        self.assertFalse(observations._order_is_212(source))
        source["background"]["write-on"]["drain_ns"] = 50
        source["background"]["read-128-util_50-off"] = {"start_ns": 60, "drain_ns": 70}
        self.assertFalse(observations._order_is_212(source))

    def test_idle_without_progress_keeps_observed_authority_and_times(self):
        topology = self.fixture("grid.json")
        profile = observations.background._profile(topology, 128)
        members = sorted(row["node_id"] for row in topology["members"])
        status = dict(
            leader=profile["placement"]["leader"]["node_id"], term=topology["term"], epoch=topology["epoch"],
            quorum=True, members=members, voters=[observations.background.fnv(name.encode()) for name in members],
            imap=dict(epoch=topology["epoch"], ready=True), commit=None, applied=None, local=None,
        )
        (self.root / "idle-before.json").write_text(json.dumps(dict(
            placement=profile["placement"], status=[dict(status, at_ns=i) for i in range(10, 13)])),
            encoding="utf-8")
        boundary = observations._progress(observations.Evidence(self.root), "idle-before", profile)
        self.assertEqual(dict(first_ns=10, last_ns=12, progress=[None] * 3), boundary)


if __name__ == "__main__":
    unittest.main()
